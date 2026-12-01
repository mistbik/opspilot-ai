# OpsPilot AI

A webhook relay with an **LLM-powered incident investigator**. FastAPI and PostgreSQL handle signed delivery, automatic retries, and dead letters. A constrained LangGraph workflow uses recorded attempts to diagnose failures and cite relevant guides. Humans approve manual retries through the API.

The local MCP server exposes five tools for health, history, failure detail, docs, and pending retry proposals. It shares the API's investigation policy, uses scoped grants, caps sessions at 30 validated calls, and records `source=mcp`.

## Results

- **116 tests passed** against isolated PostgreSQL.
- **Qwen3 1.7B** diagnosed **5/9** held-out cases versus **6/9** for the deterministic baseline. It scored **34/51** across three full-suite repeats.
- **MCP Inspector** exercised all five tools on a seeded HTTP 503 and verified scope denials and a pending approval. **Claude Desktop** connected successfully.

## Quickstart

With Docker Desktop running:

```powershell
docker compose up --build --wait
```

[API Swagger](http://127.0.0.1:8000/docs) | [Mock customer Swagger](http://127.0.0.1:8001/docs)

For local MCP, copy [the grants example](mcp-grants.example.json) to `mcp-grants.local.json` and configure a token hash and endpoint scope. Run `python -m app.mcp_server` with the matching `OPSPILOT_MCP_TOKEN` and the API's `POSTGRES_*` settings. MCP uses stdio for one local operator.

[Full setup, tests, and evaluation methodology](https://github.com/mistbik/opspilot-ai/blob/cfe3e48/README.md)
