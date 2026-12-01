import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from time import monotonic
from typing import Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

OPENAI_BASE_URL = "https://api.openai.com/v1"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_SCHEMA_FIELDS = {
    "type", "description", "enum", "properties", "required", "items",
    "minimum", "maximum", "minLength", "maxLength",
}


def _gemini_schema(schema: dict) -> dict:
    return {
        key: {name: _gemini_schema(prop) for name, prop in value.items()}
        if key == "properties" else _gemini_schema(value) if key == "items" else value
        for key, value in schema.items() if key in GEMINI_SCHEMA_FIELDS
    }


def _gemini_error_payload(content: bytes) -> dict:
    payload = json.loads(content)
    if isinstance(payload, list):
        payload = next((entry for entry in payload if isinstance(entry, dict) and "error" in entry), {})
    error = payload["error"]
    return error if isinstance(error, dict) else {}


def _gemini_error(status: int, content: bytes) -> str:
    code = f"provider_http_{status}_gemini"
    try:
        error = _gemini_error_payload(content)
        details = error.get("details") or []
        reasons = {item.get("reason") for item in details if isinstance(item, dict)}
        message = str(error.get("message", "")).lower()
    except (ValueError, KeyError, TypeError, AttributeError):
        return f"{code}_unclassified"
    if "API_KEY_INVALID" in reasons or "api key not valid" in message:
        return f"{code}_invalid_key"
    if "thought_signature" in message or "thought signature" in message:
        return f"{code}_thought_signature"
    if any(marker in message for marker in ("function_response", "function response", "tool_call_id", "tool call id")):
        return f"{code}_tool_response"
    if "function_declarations" in message or "function declaration" in message:
        return f"{code}_tool_schema"
    if error.get("status") in {"INVALID_ARGUMENT", "FAILED_PRECONDITION", "PERMISSION_DENIED",
                               "NOT_FOUND", "RESOURCE_EXHAUSTED"}:
        return f"{code}_{error['status'].lower()}"
    return f"{code}_unclassified"


class ProviderError(Exception):
    pass


class RateLimitError(ProviderError):
    def __init__(self, retry_after: str | None):
        super().__init__("provider_http_429_gemini_resource_exhausted")
        self.retry_after_seconds = 60.0
        if retry_after:
            try:
                if retry_after.isascii() and retry_after.isdigit():
                    self.retry_after_seconds = float(retry_after)
                else:
                    date = parsedate_to_datetime(retry_after)
                    self.retry_after_seconds = max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass


class AgentSettings(BaseModel):
    provider: str = "offline"
    model: str = ""
    timeout_seconds: float = Field(default=30, ge=1, le=120)
    max_steps: int = Field(default=8, ge=2, le=16)
    ollama_think: bool | None = None

    @classmethod
    def from_environment(cls):
        values = {
            field: os.environ[name]
            for field, name in {
                "provider": "OPSPILOT_AGENT_PROVIDER",
                "model": "OPSPILOT_INVESTIGATION_MODEL",
                "timeout_seconds": "OPSPILOT_AGENT_TIMEOUT_SECONDS",
                "max_steps": "OPSPILOT_AGENT_MAX_STEPS",
                "ollama_think": "OPSPILOT_OLLAMA_THINK",
            }.items()
            if os.getenv(name)
        }
        try:
            settings = cls.model_validate(values)
        except ValidationError:
            raise ProviderError("invalid_configuration") from None
        if settings.provider not in {"offline", "openai", "gemini", "ollama", "fake"}:
            raise ProviderError("invalid_provider")
        return settings


@dataclass(frozen=True)
class ToolRequest:
    id: str
    name: str
    arguments: object
    thought_signature: str | None = None


@dataclass(frozen=True)
class ModelTurn:
    text: str = ""
    calls: tuple[ToolRequest, ...] = ()
    input_tokens: int | None = None
    output_tokens: int | None = None


class LLMProvider(Protocol):
    async def complete(self, messages: list[dict], tools: list[dict], timeout: float) -> ModelTurn: ...


def _token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10_000_000 else None


def _arguments(value: object) -> object:
    if isinstance(value, str) and len(value) <= 2000:
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


class NativeProvider:
    def __init__(self, provider: str, model: str, url: str, key: str, *, think: bool | None = None):
        self.provider = provider
        self.model = model
        self.url = url
        self.key = key
        self.think = think
        self.gemini = url == f"{GEMINI_BASE_URL}/chat/completions"
        self.show_google_400 = False

    async def generate_structured(self, messages: list[dict], schema: dict,
                                  timeout: float = 30) -> dict:
        if self.provider != "ollama":
            raise ProviderError("structured_provider_not_supported")
        body = {"model": self.model, "messages": messages, "format": schema, "stream": False,
                "options": {"num_predict": 1200}}
        if self.think is not None:
            body["think"] = self.think
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        try:
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                    async with client.stream("POST", self.url, json=body, headers=headers) as response:
                        response.raise_for_status()
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > 262144:
                                raise ProviderError("provider_response_too_large")
            result = json.loads(json.loads(content)["message"]["content"])
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("provider_timeout") from None
        except httpx.HTTPStatusError as error:
            raise ProviderError(f"provider_http_{error.response.status_code}") from None
        except httpx.HTTPError:
            raise ProviderError("provider_unreachable") from None
        except (ValueError, KeyError, TypeError):
            raise ProviderError("invalid_structured_response") from None

    async def respond(self, instructions: str, data: dict, schema: dict, timeout: float) -> str:
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(data)},
        ]
        try:
            return json.dumps(await self.generate_structured(messages, schema, timeout))
        except ProviderError as error:
            if str(error) == "invalid_structured_response":
                # The graph's Pydantic validator owns the single repair.
                return ""
            raise

    def _show_gemini_400(self, content: bytes, messages: list[dict]) -> None:
        from app.agent_tools import redact

        try:
            message = _gemini_error_payload(content).get("message")
        except (ValueError, KeyError, TypeError):
            message = None
        if isinstance(message, str):
            if self.key:
                message = message.replace(self.key, "[redacted]")
            message = " ".join(redact(message).split())[:1200]
        else:
            message = "No structured error message returned."
        stage = "tool follow-up" if any(item["role"] == "tool" for item in messages) else "initial request"
        print(f"Gemini HTTP 400 ({stage}): {message}", file=sys.stderr)

    def _render_call(self, call: ToolRequest) -> dict:
        function = {"name": call.name, "arguments": call.arguments or {}}
        if self.provider != "openai":
            return {"function": function}
        function["arguments"] = json.dumps(call.arguments)
        item = {"type": "function", "id": call.id, "function": function}
        if self.gemini and call.thought_signature:
            item["extra_content"] = {"google": {"thought_signature": call.thought_signature}}
        return item

    def _messages(self, messages: list[dict]) -> list[dict]:
        rendered = []
        for message in messages:
            role = message["role"]
            item = {"role": role, "content": message.get("content", "")}
            if role == "tool":
                if self.provider == "openai":
                    item["tool_call_id"] = message["id"]
                    if self.gemini:
                        item["name"] = message["name"]
                else:
                    item["tool_name"] = message["name"]
            if message.get("calls"):
                item["tool_calls"] = [self._render_call(call) for call in message["calls"]]
                if self.gemini and not item["content"]:
                    del item["content"]
            rendered.append(item)
        return rendered

    def _parse(self, data: dict) -> ModelTurn:
        if self.provider == "openai":
            message = data["choices"][0]["message"]
            usage = data.get("usage") or {}
            counts = usage.get("prompt_tokens"), usage.get("completion_tokens")
        else:
            message = data["message"]
            counts = data.get("prompt_eval_count"), data.get("eval_count")
        calls = message.get("tool_calls") or []
        if len(calls) > 8:
            raise ProviderError("too_many_tool_calls")
        parsed = []
        for index, call in enumerate(calls):
            signature = (
                ((call.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                if self.gemini else None
            )
            if signature is not None and (not isinstance(signature, str) or len(signature) > 32768):
                raise ProviderError("invalid_provider_response")
            parsed.append(ToolRequest(
                call.get("id") or f"ollama-call-{index}",
                call["function"]["name"],
                _arguments(call["function"].get("arguments")),
                signature,
            ))
        if any(not isinstance(call.name, str) or not isinstance(call.id, str) for call in parsed):
            raise ProviderError("invalid_provider_response")
        text = message.get("content") or ""
        if not isinstance(text, str) or len(text) > 8000:
            raise ProviderError("invalid_provider_response")
        return ModelTurn(text, tuple(parsed), *map(_token_count, counts))

    async def complete(self, messages: list[dict], tools: list[dict], timeout: float) -> ModelTurn:
        if not self.gemini:
            return await self._complete_once(messages, tools, timeout)
        deadline = monotonic() + timeout
        try:
            async with asyncio.timeout(timeout):
                try:
                    return await self._complete_once(messages, tools, timeout)
                except ProviderError as error:
                    delay = uniform(0.8, 1.2)
                    if str(error) != "provider_http_503_gemini_unavailable" or deadline - monotonic() <= delay:
                        raise
                await asyncio.sleep(delay)
                return await self._complete_once(messages, tools, deadline - monotonic())
        except TimeoutError:
            raise ProviderError("provider_timeout") from None

    async def _complete_once(self, messages: list[dict], tools: list[dict], timeout: float) -> ModelTurn:
        if self.gemini:
            # Keep the strict local validators. Only translate the declaration sent over the wire.
            tools = [
                {key: value for key, value in tool.items() if key != "parameters"}
                | ({"parameters": _gemini_schema(tool["parameters"])}
                   if tool.get("parameters", {}).get("properties") else {})
                for tool in tools
            ]
        body = {
            "model": self.model, "messages": self._messages(messages),
            "stream": False,
            "tools": [{"type": "function", "function": tool} for tool in tools],
        }
        if self.gemini:
            body["max_tokens"] = 1200
        elif self.provider == "openai":
            body.update(
                max_completion_tokens=1200, parallel_tool_calls=False,
                response_format={"type": "json_object"}, store=False,
            )
        else:
            body["options"] = {"num_predict": 1200}
            if self.think is not None:
                body["think"] = self.think
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                async with client.stream("POST", self.url, json=body, headers=headers) as response:
                    if self.gemini and response.status_code == 429:
                        raise RateLimitError(response.headers.get("Retry-After"))
                    if self.gemini and response.status_code == 503:
                        raise ProviderError("provider_http_503_gemini_unavailable")
                    if not self.gemini:
                        response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 262144:
                            if response.is_error:
                                response.raise_for_status()
                            raise ProviderError("provider_response_too_large")
                    if response.is_error:
                        if self.show_google_400 and self.gemini and response.status_code == 400:
                            self._show_gemini_400(content, messages)
                        raise ProviderError(_gemini_error(response.status_code, content))
                    response.raise_for_status()
            return self._parse(json.loads(content))
        except httpx.TimeoutException:
            raise ProviderError("provider_timeout") from None
        except httpx.HTTPStatusError as error:
            raise ProviderError(f"provider_http_{error.response.status_code}") from None
        except httpx.HTTPError:
            raise ProviderError("provider_unreachable") from None
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            raise ProviderError("invalid_provider_response") from None


def provider_from_settings(settings: AgentSettings) -> LLMProvider:
    if settings.provider == "fake":
        from app.agent_fake import FakeProvider

        return FakeProvider()
    if not settings.model:
        raise ProviderError("model_not_configured")
    if settings.provider in {"openai", "gemini"}:
        base = GEMINI_BASE_URL if settings.provider == "gemini" else (
            os.getenv("OPSPILOT_OPENAI_BASE_URL") or OPENAI_BASE_URL
        ).rstrip("/")
        if base == GEMINI_BASE_URL:
            key = os.getenv("OPSPILOT_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")
            if not key:
                raise ProviderError("gemini_key_not_configured")
        elif base == OPENAI_BASE_URL:
            key = os.getenv("OPSPILOT_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
        else:
            raise ProviderError("invalid_openai_base_url")
        if not key:
            raise ProviderError("openai_key_not_configured")
        return NativeProvider("openai", settings.model, f"{base}/chat/completions", key)
    if settings.provider == "ollama":
        raw_url = os.getenv("OPSPILOT_OLLAMA_URL") or "http://127.0.0.1:11434"
        try:
            url = httpx.URL(raw_url)
        except (ValueError, httpx.InvalidURL):
            raise ProviderError("invalid_ollama_url") from None
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or url.fragment or url.query or url.path not in {"", "/"}):
            raise ProviderError("invalid_ollama_url")
        return NativeProvider("ollama", settings.model, str(url).rstrip("/") + "/api/chat",
                              os.getenv("OPSPILOT_OLLAMA_API_KEY", ""), think=settings.ollama_think)
    raise ProviderError("provider_not_enabled")
