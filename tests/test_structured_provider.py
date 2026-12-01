import asyncio
import json

import httpx
import pytest

from app.constrained_investigation import Plan
from app.llm import NativeProvider, ProviderError


@pytest.mark.parametrize("content", ['{"plan":"skip"}', '[]', 'bad JSON'])
def test_ollama_sends_schema_and_parses_only_objects(monkeypatch, content):
    original = httpx.AsyncClient
    schema = Plan.model_json_schema()
    messages = [{"role": "user", "content": "Choose checks."}]

    def respond(request):
        body = json.loads(request.content)
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        assert body["format"] == schema and body["messages"] == messages
        assert body["think"] is False and "tools" not in body
        return httpx.Response(200, json={"message": {"content": content}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(respond), **kwargs
    ))
    provider = NativeProvider("ollama", "test-model", "http://127.0.0.1:11434/api/chat", "", think=False)
    if content == '{"plan":"skip"}':
        result = asyncio.run(provider.generate_structured(messages, schema))
        assert Plan.model_validate(result).plan == "skip"
    else:
        with pytest.raises(ProviderError, match="^invalid_structured_response$"):
            asyncio.run(provider.generate_structured(messages, schema))
