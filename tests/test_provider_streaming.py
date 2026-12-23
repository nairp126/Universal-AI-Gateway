"""
Streaming adapters, fed with each provider's wire format through a fake HTTP
transport. No real provider is called.
"""

import inspect
import json
import struct
import zlib
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx
import pytest

from app.api import routes
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.base import ProviderError
from app.providers.bedrock_provider import BedrockProvider
from app.providers.google_provider import GoogleProvider
from app.providers.openai_provider import OpenAIProvider
from app.schemas.chat import ChatRequest
from app.services.cost_calculator import calculate_cost


def _request(model: str) -> ChatRequest:
    return ChatRequest(model=model, messages=[{"role": "user", "content": "hi"}], stream=True)


def _sse(*events) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _aws_frame(event_type: str, payload: dict, message_type: str = "event") -> bytes:
    """Encode one message of the AWS binary event stream."""
    type_header = ":event-type" if message_type == "event" else ":exception-type"
    headers = b""
    for name, value in ((":message-type", message_type), (type_header, event_type)):
        headers += bytes([len(name)]) + name.encode() + b"\x07" + struct.pack(">H", len(value)) + value.encode()
    body = json.dumps(payload).encode()
    prelude = struct.pack(">II", len(headers) + len(body) + 16, len(headers))
    message = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + body
    return message + struct.pack(">I", zlib.crc32(message))


ANTHROPIC = _sse(
    {"type": "message_start", "message": {"usage": {"input_tokens": 25, "output_tokens": 1}}},
    {"type": "ping"},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lo"}},
    {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 15}},
    {"type": "message_stop"},
)

GEMINI = _sse(
    {"candidates": [{"content": {"parts": [{"text": "Hel"}]}}], "usageMetadata": {"promptTokenCount": 25}},
    {
        "candidates": [{"content": {"parts": [{"text": "lo"}]}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 25, "candidatesTokenCount": 10, "thoughtsTokenCount": 5},
    },
)

BEDROCK = (
    _aws_frame("messageStart", {"role": "assistant"})
    + _aws_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Hel"}})
    + _aws_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "lo"}})
    + _aws_frame("messageStop", {"stopReason": "max_tokens"})
    + _aws_frame("metadata", {"usage": {"inputTokens": 25, "outputTokens": 15, "totalTokens": 40}})
)

OPENAI = _sse(
    {"model": "gpt-6.2-sol-2024-08-06", "choices": [{"index": 0, "delta": {"content": "Hello"}}], "usage": None},
    {"model": "gpt-6.2-sol-2024-08-06", "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}], "usage": None},
    {"model": "gpt-6.2-sol-2024-08-06", "choices": [], "usage": {"prompt_tokens": 25, "completion_tokens": 15}},
) + b"data: [DONE]\n\n"

CASES = [
    (AnthropicProvider, "claude-haiku-5-5", ANTHROPIC),
    (GoogleProvider, "gemini-3.5-flash-lite", GEMINI),
    (BedrockProvider, "bedrock/claude-haiku-5-5", BEDROCK),
    (OpenAIProvider, "gpt-6.2-sol", OPENAI),
]


def _provider(cls, body: bytes, status: int = 200):
    provider = cls()
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, content=body)

    base_url = provider._client.base_url
    provider._client = httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler))
    provider._circuit = MagicMock(
        is_available=AsyncMock(return_value=True), record_success=AsyncMock(), record_failure=AsyncMock()
    )
    if cls is BedrockProvider:
        provider._aws_access_key, provider._aws_secret_key = "test-key", "test-secret"
    return provider, seen


RESERVATION = object()


async def _run_route(monkeypatch, provider, model):
    """Run the gateway's stream route and return (chunks, budget settlement, log entry)."""
    monkeypatch.setenv("MOCK_LLM", "false")
    monkeypatch.setattr(routes._routing_engine, "get_provider", lambda name: provider)
    settle, log = AsyncMock(), AsyncMock()
    monkeypatch.setattr(routes._budget_manager, "settle", settle)
    monkeypatch.setattr(routes.request_logger, "log_request_async", log)

    response = await routes._handle_streaming(
        _request(model), "r1", "c1", 0.0, MagicMock(), "tenant-1", api_key_id="key-1", reservation=RESERVATION,
    )
    chunks = [chunk async for chunk in response.body_iterator]
    return chunks, settle, log.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("cls,model,body", CASES)
async def test_stream_is_openai_format_and_cost_uses_reported_tokens(monkeypatch, cls, model, body):
    provider, _ = _provider(cls, body)

    chunks, settle, logged = await _run_route(monkeypatch, provider, model)

    assert chunks[-1] == "data: [DONE]\n\n"
    assert sum("[DONE]" in chunk for chunk in chunks) == 1
    events = [json.loads(chunk[6:]) for chunk in chunks[:-1]]
    assert all(event["choices"] for event in events), "usage chunk must not reach the client"
    assert "".join(e["choices"][0]["delta"].get("content", "") for e in events) == "Hello"
    assert events[-1]["choices"][0]["finish_reason"] == "length"

    expected = calculate_cost(model, 25, 15)
    assert expected > 0
    assert (logged["prompt_tokens"], logged["completion_tokens"]) == (25, 15)
    assert logged["cost_usd"] == Decimal(str(expected))
    assert logged["api_key_id"] == "key-1"
    settle.assert_awaited_once_with(RESERVATION, Decimal(str(expected)))


@pytest.mark.asyncio
@pytest.mark.parametrize("cls,model,body", CASES)
async def test_rejected_request_reports_an_error_and_costs_nothing(monkeypatch, cls, model, body):
    provider, _ = _provider(cls, b'{"error": {"message": "nope"}}', status=400)

    chunks, _, logged = await _run_route(monkeypatch, provider, model)

    assert "provider_error" in chunks[0]
    assert "nope" in chunks[0]
    assert logged["cost_usd"] == 0


@pytest.mark.asyncio
async def test_error_event_inside_a_stream_is_raised():
    body = _aws_frame("throttlingException", {"message": "slow down"}, message_type="exception")
    provider, _ = _provider(BedrockProvider, body)

    with pytest.raises(ProviderError, match="slow down"):
        [chunk async for chunk in provider.stream_completion(_request("bedrock/claude-haiku-5-5"))]


@pytest.mark.asyncio
async def test_bedrock_requests_are_signed():
    provider, seen = _provider(BedrockProvider, BEDROCK)

    [chunk async for chunk in provider.stream_completion(_request("bedrock/claude-haiku-5-5"))]

    assert seen[0].headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-key/")
    assert "/model/global.anthropic.claude-haiku-5-5/converse-stream" in str(seen[0].url)


@pytest.mark.asyncio
async def test_temporary_aws_credentials_are_sent():
    provider, seen = _provider(BedrockProvider, BEDROCK)
    provider._aws_session_token = "temporary-token"

    [chunk async for chunk in provider.stream_completion(_request("bedrock/claude-haiku-5-5"))]

    assert seen[0].headers["x-amz-security-token"] == "temporary-token"


@pytest.mark.asyncio
async def test_bedrock_uses_the_aws_credential_chain(monkeypatch):
    provider, seen = _provider(BedrockProvider, BEDROCK)
    provider._aws_access_key = provider._aws_secret_key = None
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "chain-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "chain-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "chain-token")

    [chunk async for chunk in provider.stream_completion(_request("bedrock/claude-haiku-5-5"))]

    assert "Credential=chain-key/" in seen[0].headers["authorization"]
    assert seen[0].headers["x-amz-security-token"] == "chain-token"


def test_gemini_key_is_never_part_of_a_url(monkeypatch):
    monkeypatch.setattr(routes.get_settings().providers, "google_api_key", "secret-gemini-key")
    provider = GoogleProvider()

    assert provider._client.headers["x-goog-api-key"] == "secret-gemini-key"
    assert "?key=" not in inspect.getsource(GoogleProvider)


@pytest.mark.asyncio
async def test_cost_is_recorded_when_the_client_disconnects(monkeypatch):
    """A client that leaves mid-stream must still be charged and logged."""
    recorded = []
    first_chunk_sent = anyio.Event()

    async def endless_stream(request):
        yield 'data: {"choices": [{"index": 0, "delta": {"content": "Hello"}}]}\n\n'
        await anyio.sleep_forever()

    async def settle(reservation, cost):
        await anyio.sleep(0)  # a real Redis call suspends here
        recorded.append("cost")

    async def log(**entry):
        await anyio.sleep(0)
        recorded.append("log")

    provider = MagicMock(stream_completion=endless_stream)
    monkeypatch.setenv("MOCK_LLM", "false")
    monkeypatch.setattr(routes._routing_engine, "get_provider", lambda name: provider)
    monkeypatch.setattr(routes._budget_manager, "settle", settle)
    monkeypatch.setattr(routes.request_logger, "log_request_async", log)
    response = await routes._handle_streaming(
        _request("gpt-6.2-sol"), "r1", "c1", 0.0, MagicMock(), "tenant-1", reservation=RESERVATION
    )

    async def consume():
        async for _ in response.body_iterator:
            first_chunk_sent.set()

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        await first_chunk_sent.wait()
        group.cancel_scope.cancel()  # what Starlette does on disconnect

    assert recorded == ["cost", "log"]
