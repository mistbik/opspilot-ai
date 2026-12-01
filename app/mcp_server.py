import hashlib
import hmac
import os
import sys
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated
from uuid import uuid4

from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from app.agent_audit import AuditedExecutor, finish_run, start_run
from app.agent_tools import Scope
from app.llm import AgentSettings

ResourceId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Query = Annotated[str, Field(strict=True, min_length=1, max_length=180)]
MAX_GRANT_BYTES = 64 * 1024
MAX_SESSION_CALLS = 30
TOOL_TIMEOUT_MS = 3000


def require_mcp_schema(engine) -> None:
    try:
        with engine.connect() as connection:
            schema = inspect(connection)
            ready = all(
                schema.has_table(table) and any(column["name"] == "source" for column in schema.get_columns(table))
                for table in ("agent_runs", "agent_tool_calls", "retry_approvals")
            )
    except SQLAlchemyError:
        raise ValueError("MCP database unavailable") from None
    if not ready:
        raise ValueError("Run the API once to apply schema changes before starting MCP")


class InvestigationServer(FastMCP):
    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                raise ToolError("Invalid investigation arguments") from None
            raise


class ProposalGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint_id: ResourceId
    delivery_id: ResourceId


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    endpoint_ids: list[ResourceId] = Field(min_length=1, max_length=100)
    retry_proposals: list[ProposalGrant] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_proposal_scope(self):
        if any(proposal.endpoint_id not in self.endpoint_ids for proposal in self.retry_proposals):
            raise ValueError("Proposal endpoint must be in the grant scope")
        return self


class Grants(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grants: list[Grant] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def check_unique_tokens(self):
        if len({grant.token_sha256 for grant in self.grants}) != len(self.grants):
            raise ValueError("Token hashes must be unique")
        return self


def authenticate(token: str, path: Path) -> Grant:
    if not 32 <= len(token) <= 256:
        raise ValueError("MCP authentication failed")
    try:
        with path.open("rb") as config:
            raw = config.read(MAX_GRANT_BYTES + 1)
        if len(raw) > MAX_GRANT_BYTES:
            raise ValueError
        configured = Grants.model_validate_json(raw)
    except (OSError, ValueError):
        raise ValueError("Invalid MCP grant configuration") from None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    matched = None
    for grant in configured.grants:
        if hmac.compare_digest(digest, grant.token_sha256):
            matched = grant
    if matched is None:
        raise ValueError("MCP authentication failed")
    return matched


def create_server(grant: Grant, engine) -> FastMCP:
    server = InvestigationServer("OpsPilot AI")
    calls = 0
    lock = Lock()
    allowed_endpoints = frozenset(grant.endpoint_ids)
    proposal_grants = frozenset((item.endpoint_id, item.delivery_id) for item in grant.retry_proposals)

    def count_call() -> None:
        nonlocal calls
        with lock:
            if calls >= MAX_SESSION_CALLS:
                raise ToolError("MCP session call limit reached")
            calls += 1

    def run_tool(name: str, scope: Scope, arguments: dict):
        count_call()
        run_id = uuid4()
        started = monotonic()
        executor = AuditedExecutor(
            engine, source="mcp", allowed_endpoints=allowed_endpoints, proposal_grants=proposal_grants,
        )
        try:
            start_run(engine, run_id, scope, AgentSettings(provider="mcp"), source="mcp")
            try:
                return executor.run(name, arguments, scope, TOOL_TIMEOUT_MS)
            finally:
                trace = executor.trace
                error = trace[0]["error"]
                report = {"status": "incomplete" if error else "completed", "error": error, "warnings": []}
                finish_run(engine, run_id, report, 0, trace, round((monotonic() - started) * 1000))
        except HTTPException as error:
            raise ToolError(str(error.detail)) from None
        except Exception:
            raise ToolError("Investigation or audit storage unavailable") from None

    @server.tool()
    def get_endpoint_health(endpoint_id: ResourceId) -> dict[str, int | str | bool | None]:
        """Return whether the endpoint is enabled and its last recorded HTTP status and outcome. No live probe."""
        return run_tool("get_endpoint_health", Scope(endpoint_id), {})

    @server.tool()
    def get_delivery_history(endpoint_id: ResourceId, delivery_id: ResourceId | None = None) -> list[dict[str, int | str | None]]:
        """Return up to 20 recent attempts with delivery ID, state, attempt number, HTTP status, and outcome."""
        return run_tool("get_delivery_history", Scope(endpoint_id, delivery_id), {})

    @server.tool()
    def get_delivery_failure(endpoint_id: ResourceId, delivery_id: ResourceId) -> dict[str, int | str | None] | None:
        """Return the latest completed failure for a delivery owned by this endpoint, or no failure."""
        return run_tool("get_delivery_failure", Scope(endpoint_id, delivery_id), {"delivery_id": delivery_id})

    @server.tool()
    def search_documentation(endpoint_id: ResourceId, query: Query) -> list[dict[str, str]]:
        """Return relevant local guide filenames and bounded, redacted excerpts for a short keyword query."""
        return run_tool("search_documentation", Scope(endpoint_id), {"query": query})

    @server.tool()
    def request_retry_approval(endpoint_id: ResourceId, delivery_id: ResourceId) -> dict[str, str]:
        """Request a pending approval for an eligible dead-lettered delivery with an exact delivery grant.

        Returns the pending approval ID, status, and source. A human must review and approve through the operator API.
        This tool cannot approve, queue, or execute a retry.
        """
        proposal = run_tool("request_retry_approval", Scope(endpoint_id, delivery_id), {"delivery_id": delivery_id})
        return {key: str(proposal[key]) for key in ("approval_id", "status", "source")}

    return server


def main() -> int:
    token = os.environ.get("OPSPILOT_MCP_TOKEN", "")
    try:
        grant = authenticate(
            token,
            Path(os.environ.get("OPSPILOT_MCP_GRANTS_FILE", "mcp-grants.local.json")),
        )
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    from app.database import engine

    operator_token = os.environ.get("OPSPILOT_OPERATOR_TOKEN", "")
    if hmac.compare_digest(token.encode("utf-8"), operator_token.encode("utf-8")):
        print("MCP and operator API require separate tokens", file=sys.stderr)
        return 1

    try:
        require_mcp_schema(engine)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    create_server(grant, engine).run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
