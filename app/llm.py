import asyncio
import json
import os

import httpx
from pydantic import BaseModel, Field, ValidationError


class ProviderError(Exception):
    pass


class AgentSettings(BaseModel):
    provider: str = "offline"
    model: str = ""
    timeout_seconds: float = Field(default=30, ge=1, le=120)
    ollama_think: bool | None = None

    @classmethod
    def from_environment(cls):
        values = {
            field: os.environ[name]
            for field, name in {
                "provider": "OPSPILOT_AGENT_PROVIDER",
                "model": "OPSPILOT_INVESTIGATION_MODEL",
                "timeout_seconds": "OPSPILOT_AGENT_TIMEOUT_SECONDS",
                "ollama_think": "OPSPILOT_OLLAMA_THINK",
            }.items()
            if os.getenv(name)
        }
        try:
            settings = cls.model_validate(values)
        except ValidationError:
            raise ProviderError("invalid_configuration") from None
        if settings.provider not in {"offline", "ollama", "fake"}:
            raise ProviderError("invalid_provider")
        return settings


class NativeProvider:
    def __init__(self, model: str, url: str, key: str, *, think: bool | None = None):
        self.model = model
        self.url = url
        self.key = key
        self.think = think

    async def generate_structured(self, messages: list[dict], schema: dict,
                                  timeout: float = 30) -> dict:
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


def provider_from_settings(settings: AgentSettings):
    if settings.provider == "fake":
        from app.agent_fake import FakeProvider

        return FakeProvider()
    if not settings.model:
        raise ProviderError("model_not_configured")
    if settings.provider == "ollama":
        raw_url = os.getenv("OPSPILOT_OLLAMA_URL") or "http://127.0.0.1:11434"
        try:
            url = httpx.URL(raw_url)
        except (ValueError, httpx.InvalidURL):
            raise ProviderError("invalid_ollama_url") from None
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or url.fragment or url.query or url.path not in {"", "/"}):
            raise ProviderError("invalid_ollama_url")
        return NativeProvider(settings.model, str(url).rstrip("/") + "/api/chat",
                              os.getenv("OPSPILOT_OLLAMA_API_KEY", ""), think=settings.ollama_think)
    raise ProviderError("provider_not_enabled")
