import hashlib
import hmac
import os
import sys
from pathlib import Path
from threading import Lock
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, model_validator

ResourceId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Query = Annotated[str, Field(strict=True, min_length=1, max_length=180)]
MAX_GRANT_BYTES = 64 * 1024
MAX_SESSION_CALLS = 30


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


def create_server(grant: Grant) -> FastMCP:
    server = FastMCP("OpsPilot AI")
    calls = 0
    lock = Lock()

    def unavailable(endpoint_id: int) -> None:
        nonlocal calls
        with lock:
            if calls >= MAX_SESSION_CALLS:
                raise ToolError("MCP session call limit reached")
            calls += 1
        if endpoint_id not in grant.endpoint_ids:
            raise ToolError("Endpoint is outside the MCP grant")
        raise ToolError("Tool is unavailable in this skeleton")

    @server.tool()
    def get_endpoint_health(endpoint_id: ResourceId) -> None:
        """Return whether the endpoint is enabled and its last recorded HTTP status and outcome. No live probe."""
        unavailable(endpoint_id)

    @server.tool()
    def get_delivery_history(endpoint_id: ResourceId, delivery_id: ResourceId | None = None) -> None:
        """Return up to 20 recent attempts with delivery ID, state, attempt number, HTTP status, and outcome."""
        unavailable(endpoint_id)

    @server.tool()
    def get_delivery_failure(endpoint_id: ResourceId, delivery_id: ResourceId) -> None:
        """Return the latest completed failure for a delivery owned by this endpoint, or no failure."""
        unavailable(endpoint_id)

    @server.tool()
    def search_documentation(endpoint_id: ResourceId, query: Query) -> None:
        """Return relevant local guide filenames and bounded, redacted excerpts for a short keyword query."""
        unavailable(endpoint_id)

    @server.tool()
    def request_retry_approval(endpoint_id: ResourceId, delivery_id: ResourceId) -> None:
        """Request a pending approval for an eligible dead-lettered delivery with an exact delivery grant.

        Returns the pending approval ID and status. A human must review and approve through the operator API.
        This tool cannot approve, queue, or execute a retry.
        """
        unavailable(endpoint_id)

    return server


def main() -> int:
    try:
        grant = authenticate(
            os.environ.pop("OPSPILOT_MCP_TOKEN", ""),
            Path(os.environ.get("OPSPILOT_MCP_GRANTS_FILE", "mcp-grants.local.json")),
        )
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    create_server(grant).run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
