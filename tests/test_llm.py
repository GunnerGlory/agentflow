import httpx
import pytest

from app.config import Settings
from app.llm import LLMError, OpenAICompatibleClient


def client_with(handler):
    c = OpenAICompatibleClient(Settings(llm_provider="openai", llm_max_retries=2))
    c.http = httpx.AsyncClient(base_url="http://llm", transport=httpx.MockTransport(handler))
    return c


async def _noop(*_):
    return None


async def test_retries_transient_then_succeeds(monkeypatch):
    monkeypatch.setattr("app.llm.asyncio.sleep", _noop)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    r = await client_with(handler).complete("sys", [{"role": "user", "content": "hi"}])
    assert r.text == '{"ok": true}' and r.input_tokens == 5 and calls["n"] == 3


async def test_non_retryable_fails_fast():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    with pytest.raises(LLMError):
        await client_with(handler).complete("sys", [])
    assert calls["n"] == 1
