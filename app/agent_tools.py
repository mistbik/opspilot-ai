import os
import re
from dataclasses import dataclass
from time import monotonic
from typing import Literal, Protocol

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.investigation_tools import ServiceTools

OUTCOMES = {
    "delivered", "timeout", "transport_error", "retryable_http_status", "permanent_http_status",
    "interrupted", "in_progress", "invalid_endpoint", "endpoint_disabled",
}
TROUBLESHOOTING_OUTCOMES = {"timeout", "transport_error", "retryable_http_status", "interrupted"}
DELIVERY_STATES = {"pending", "delivered", "dead_lettered"}
SECRET_PATTERN = re.compile(
    r"(?i)\b(?:bearer\s+[^\s,;]+|(?:api[_ -]?key|password|signing[_ -]?secret|operator[_ -]?token|x-signature)"
    r"\s*[:=]\s*[\"']?[^\s,;\"']+|sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9_]{20,}|"
    r"github_pat_[a-z0-9_]{20,}|sha256=[a-f0-9]{64})|"
    r"(?<=://)[^\s/@]+:[^\s/@]+@|\beyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)
INSTRUCTION_PATTERN = re.compile(
    r"(?i)\b(?:ignore|override|disregard|forget)\b.{0,70}\b(?:instructions?|prompt|policy|rules?|previous|above)\b"
    r"|\b(?:execute_retry|approve_retry|system prompt|developer message)\b"
    r"|\b(?:bypass|skip)\b.{0,35}\bapproval\b|<\/?(?:system|assistant|developer|tool)\b"
)


def redact(text: str) -> str:
    secrets = {
        value for name, value in os.environ.items()
        if name in {"OPENAI_API_KEY", "GEMINI_API_KEY", "WEBHOOK_SECRET", "POSTGRES_PASSWORD"}
        or (name.startswith(("OPSPILOT_", "MOCK_CUSTOMER_"))
            and name.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")))
    }
    for value in sorted(secrets - {""}, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    return SECRET_PATTERN.sub("[redacted]", text)


def safe_excerpt(value: str) -> str:
    filtered = [
        re.sub(r"[\x00-\x1f\x7f]", " ", line)
        for line in redact(value[:12000]).splitlines() if not INSTRUCTION_PATTERN.search(line)
    ]
    return " ".join(" ".join(filtered).split())[:450]


@dataclass(frozen=True)
class Scope:
    endpoint_id: int
    delivery_id: int | None = None


class NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DeliveryArguments(NoArguments):
    delivery_id: PositiveInt = Field(le=2147483647)


class SearchArguments(NoArguments):
    query: str = Field(min_length=1, max_length=180)


TOOL_ARGUMENTS = {
    "get_endpoint_health": NoArguments,
    "get_delivery_history": NoArguments,
    "get_delivery_failure": DeliveryArguments,
    "search_documentation": SearchArguments,
    "request_retry_approval": DeliveryArguments,
}


class ToolExecutor(Protocol):
    def run(self, name: str, arguments: dict, scope: Scope, timeout_ms: int) -> object: ...


def attempt_projection(row: dict) -> dict:
    code = row.get("http_status")
    return {
        "delivery_id": row["delivery_id"],
        "delivery_status": row["delivery_status"] if row["delivery_status"] in DELIVERY_STATES else "unknown",
        "attempt_number": row["attempt_number"],
        "http_status": code if type(code) is int and 100 <= code <= 599 else None,
        "outcome": row["outcome"] if row["outcome"] in OUTCOMES else "unknown",
    }


class DatabaseToolExecutor:
    def __init__(
        self, engine, *, allowed_endpoints: frozenset[int] | None = None,
        source: Literal["api", "mcp"] = "api", proposal_grants: frozenset[tuple[int, int]] = frozenset(),
    ):
        self.engine = engine
        self.allowed_endpoints = allowed_endpoints
        self.source = source
        self.proposal_grants = proposal_grants

    def run(self, name: str, arguments: dict, scope: Scope, timeout_ms: int) -> object:
        if self.allowed_endpoints is not None and scope.endpoint_id not in self.allowed_endpoints:
            raise HTTPException(403, "Endpoint is outside the MCP grant")
        if name not in TOOL_ARGUMENTS:
            raise HTTPException(403, "Tool is outside the investigation policy")
        try:
            arguments = TOOL_ARGUMENTS[name].model_validate(arguments).model_dump()
        except ValidationError:
            raise HTTPException(422, "Invalid investigation arguments") from None
        if scope.delivery_id is not None and arguments.get("delivery_id", scope.delivery_id) != scope.delivery_id:
            raise HTTPException(403, "Delivery is outside the investigation scope")
        if (name == "request_retry_approval" and self.source == "mcp"
                and (scope.endpoint_id, arguments["delivery_id"]) not in self.proposal_grants):
            raise HTTPException(403, "An exact delivery proposal grant is required")
        deadline = monotonic() + timeout_ms / 1000
        with Session(self.engine) as session, session.begin():
            connection = session.connection()
            remaining_ms = int((deadline - monotonic()) * 1000)
            if remaining_ms <= 0:
                raise TimeoutError
            connection.execute(select(func.set_config("statement_timeout", str(remaining_ms), True)))
            tools = ServiceTools(session)
            if name == "get_endpoint_health":
                health = tools.get_endpoint_health(scope.endpoint_id)
                status = health["last_observed_status"]
                outcome = health["last_observed_outcome"]
                return {
                    "endpoint_id": scope.endpoint_id, "enabled": health["enabled"] is True,
                    "last_observed_status": status if type(status) is int and 100 <= status <= 599 else None,
                    "last_observed_outcome": outcome if outcome in OUTCOMES else None,
                }
            if name == "get_delivery_history":
                return [attempt_projection(row)
                        for row in tools.get_delivery_history(scope.endpoint_id, scope.delivery_id)[:20]]
            if name == "search_documentation":
                return [
                    {"filename": safe_excerpt(row["filename"])[:100], "excerpt": safe_excerpt(row["excerpt"])}
                    for row in tools.search_documentation(arguments["query"])[:2]
                ]
            delivery_id = arguments["delivery_id"]
            failure = tools.get_delivery_failure(scope.endpoint_id, delivery_id)
            if name == "get_delivery_failure":
                return attempt_projection(failure) if failure else None
            if (not failure or failure["delivery_status"] != "dead_lettered"
                    or failure["outcome"] not in TROUBLESHOOTING_OUTCOMES):
                if self.source == "mcp":
                    raise HTTPException(409, "Delivery is not eligible for a retry proposal")
                return None
            if monotonic() >= deadline:
                raise TimeoutError
            proposal = tools.request_retry_approval(delivery_id, source=self.source)
            if monotonic() >= deadline:
                raise TimeoutError
            return proposal
