"""Tests for RoutingEngine.stream_request."""

from unittest.mock import MagicMock

import pytest

from app.schemas.chat import ChatRequest
from app.services.router import RoutingEngine


def _request() -> ChatRequest:
    return ChatRequest(model="gpt-6.2-sol", messages=[{"role": "user", "content": "hi"}], stream=True)


@pytest.mark.asyncio
async def test_mock_stream_yields_text_chunks(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "true")

    stream, decision = await RoutingEngine().stream_request(_request(), request_id="r1")
    chunks = [chunk async for chunk in stream]

    assert decision.provider == "mock"
    assert chunks and all(isinstance(chunk, str) for chunk in chunks)
    assert chunks[-1] == "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_provider_stream_returns_decision(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "false")
    engine = RoutingEngine()

    async def fake_stream(request):
        yield f"data: {request.model}\n\n"

    provider = MagicMock()
    provider.stream_completion = fake_stream
    engine.get_provider = MagicMock(return_value=provider)

    stream, decision = await engine.stream_request(_request(), request_id="r2")

    assert [chunk async for chunk in stream] == ["data: gpt-6.2-sol\n\n"]
    assert decision.success
    assert decision.original_model == "gpt-6.2-sol"
