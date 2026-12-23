"""Streaming fails over, but only before anything has reached the client."""

import httpx
import pytest

from app.providers.base import ProviderError, ProviderTimeoutError
from app.schemas.chat import ChatRequest
from app.services.router import RoutingEngine


class FakeProvider:
    def __init__(self, chunks=(), fail=None, fail_after=None):
        self.chunks, self.fail, self.fail_after = chunks, fail, fail_after
        self.models = []

    async def stream_completion(self, request):
        self.models.append(request.model)
        if self.fail:
            raise self.fail
        for chunk in self.chunks:
            yield chunk
        if self.fail_after:
            raise self.fail_after


def _engine(monkeypatch, **providers):
    monkeypatch.setenv("MOCK_LLM", "false")
    engine = RoutingEngine()
    monkeypatch.setattr(engine, "get_provider", providers.get)
    return engine


def _request():
    return ChatRequest(model="gpt-6.2-sol", stream=True, messages=[{"role": "user", "content": "Hi"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    ProviderError("down", provider="openai", status_code=503),
    ProviderTimeoutError("openai", 1),
    httpx.ConnectError("refused"),
])
async def test_a_provider_that_cannot_start_is_replaced(monkeypatch, failure):
    backup = FakeProvider(chunks=["a", "b"])
    engine = _engine(monkeypatch, openai=FakeProvider(fail=failure), anthropic=backup)

    stream, decision = await engine.stream_request(_request(), "r1")

    assert [chunk async for chunk in stream] == ["a", "b"]
    assert (decision.provider, decision.resolved_model) == ("anthropic", "claude-sonnet-5-6")
    assert backup.models == ["claude-sonnet-5-6"]
    assert decision.timed_out == (["gpt-6.2-sol"] if isinstance(failure, ProviderTimeoutError) else [])


@pytest.mark.asyncio
async def test_no_fallback_once_text_has_been_sent(monkeypatch):
    backup = FakeProvider(chunks=["other"])
    broken = FakeProvider(chunks=["a"], fail_after=ProviderError("lost", provider="openai"))
    engine = _engine(monkeypatch, openai=broken, anthropic=backup)

    stream, _ = await engine.stream_request(_request(), "r1")

    with pytest.raises(ProviderError, match="lost"):
        [chunk async for chunk in stream]
    assert backup.models == []


@pytest.mark.asyncio
async def test_a_rejected_request_is_not_sent_elsewhere(monkeypatch):
    backup = FakeProvider(chunks=["a"])
    rejected = FakeProvider(fail=ProviderError("bad input", provider="openai", status_code=400))
    engine = _engine(monkeypatch, openai=rejected, anthropic=backup)

    with pytest.raises(ProviderError, match="bad input"):
        await engine.stream_request(_request(), "r1")
    assert backup.models == []


@pytest.mark.asyncio
async def test_fallback_respects_the_allowed_models(monkeypatch):
    backup = FakeProvider(chunks=["a"])
    engine = _engine(
        monkeypatch,
        openai=FakeProvider(fail=ProviderError("down", provider="openai", status_code=503)),
        anthropic=backup,
    )

    with pytest.raises(ProviderError, match="All providers failed"):
        await engine.stream_request(_request(), "r1", allowed=["gpt-6.2-sol"])
    assert backup.models == []
