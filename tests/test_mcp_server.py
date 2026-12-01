import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys

import pytest

from app.mcp_server import MAX_SESSION_CALLS, authenticate


@pytest.fixture
def grant_file(tmp_path):
    token = secrets.token_urlsafe(32)
    path = tmp_path / "grants.json"
    path.write_text(json.dumps({"grants": [{
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "endpoint_ids": [7],
        "retry_proposals": [{"endpoint_id": 7, "delivery_id": 31}],
    }]}), encoding="utf-8")
    return path, token


def test_token_selects_its_grant(grant_file):
    path, token = grant_file
    grant = authenticate(token, path)
    assert grant.endpoint_ids == [7]
    assert grant.retry_proposals[0].delivery_id == 31
    with pytest.raises(ValueError, match="authentication failed"):
        authenticate(secrets.token_urlsafe(32), path)


def test_out_of_scope_proposal_invalidates_config(grant_file):
    path, token = grant_file
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["grants"][0]["retry_proposals"][0]["endpoint_id"] = 8
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid MCP grant configuration"):
        authenticate(token, path)


@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_invalid_token_fails_on_stderr_only(grant_file, missing):
    path, _ = grant_file
    env = {**os.environ, "OPSPILOT_MCP_GRANTS_FILE": str(path)}
    env.pop("OPSPILOT_MCP_TOKEN", None)
    if not missing:
        env["OPSPILOT_MCP_TOKEN"] = secrets.token_urlsafe(32)
    result = subprocess.run(
        [sys.executable, "-m", "app.mcp_server"], env=env, capture_output=True, timeout=15,
    )
    assert result.returncode == 1 and result.stdout == b""
    assert b"MCP authentication failed" in result.stderr


def test_stdio_discovery_scope_and_hygiene(grant_file):
    path, token = grant_file
    env = {**os.environ, "OPSPILOT_MCP_GRANTS_FILE": str(path), "OPSPILOT_MCP_TOKEN": token}

    async def check():
        pipe = asyncio.subprocess.PIPE
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.mcp_server", env=env, stdin=pipe, stdout=pipe, stderr=pipe,
        )

        async def send(method, params=None, request_id=None):
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = params
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write(json.dumps(message).encode() + b"\n")
            await process.stdin.drain()
            if request_id is not None:
                response = json.loads(await asyncio.wait_for(process.stdout.readline(), 10))
                assert response["jsonrpc"] == "2.0" and response["id"] == request_id
                return response["result"]

        try:
            await send("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            }, 1)
            await send("notifications/initialized")
            response = await send("tools/list", request_id=2)
            assert {tool["name"] for tool in response["tools"]} == {
                "get_endpoint_health", "get_delivery_history", "get_delivery_failure",
                "search_documentation", "request_retry_approval",
            }
            assert len(response["tools"]) == 5
            descriptions = {tool["name"]: tool["description"] for tool in response["tools"]}
            assert all("Return" in text for text in descriptions.values())
            proposal = descriptions["request_retry_approval"]
            assert "pending approval" in proposal and "A human must review and approve" in proposal
            assert "cannot approve, queue, or execute" in proposal
            for request_id, endpoint_id, expected in [
                (3, 8, "outside the MCP grant"), (4, 7, "unavailable in this skeleton"),
            ]:
                result = await send("tools/call", {
                    "name": "get_endpoint_health", "arguments": {"endpoint_id": endpoint_id},
                }, request_id)
                assert result["isError"] and expected in result["content"][0]["text"]
            for index in range(2, MAX_SESSION_CALLS + 1):
                result = await send("tools/call", {
                    "name": "get_endpoint_health", "arguments": {"endpoint_id": 7},
                }, index + 3)
                expected = "session call limit reached" if index == MAX_SESSION_CALLS else "unavailable"
                assert result["isError"] and expected in result["content"][0]["text"]
            process.stdin.close()
            stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
            assert stdout == b"" and process.returncode == 0
            assert token.encode() not in stderr
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(check())
