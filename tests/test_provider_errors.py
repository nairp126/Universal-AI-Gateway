"""What the real adapters do with rejected and cut-off replies."""

import httpx
import pytest

from app.core.config import get_settings
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.base import ProviderError
from app.providers.bedrock_provider import BedrockProvider
from app.providers.google_provider import GoogleProvider
from app.providers.openai_provider import OpenAIProvider
from app.schemas.chat import ChatRequest
from app.services.router import RoutingEngine
from tests.test_provider_streaming import _provider
from tests.test_tools_and_images import _request, _sse

PROVIDERS = [
    (OpenAIProvider, "openai", "gpt-6.2-sol"),
    (AnthropicProvider, "anthropic", "claude-sonnet-5-6"),
    (GoogleProvider, "google", "gemini-3.8-flash"),
    (BedrockProvider, "bedrock", "bedrock/claude-sonnet-5-6"),
]


@pytest.fixture(autouse=True)
def _real_calls(monkeypatch):
    monkeypatch.setattr(get_settings(), "mock_llm", False)
    providers = get_settings().providers
    for name in ("openai_api_key", "anthropic_api_key", "google_api_key",
                 "aws_access_key_id", "aws_secret_access_key"):
        monkeypatch.setattr(providers, name, "test-key")


def _adapter(cls, status, body):
    provider, seen = _provider(cls, b"")

    def handle(request):
        seen.append(request)
        return httpx.Response(status, json=body)

    base = provider._client.base_url
    provider._client = httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handle))
    return provider, seen


class _Other:
    """A configured provider that is down, and records being called."""

    def __init__(self, name, calls):
        self.name, self.calls = name, calls

    def is_configured(self):
        return True

    def _fail(self):
        self.calls.append(self.name)
        raise ProviderError("down", provider=self.name, status_code=503)

    async def chat_completion(self, request):
        self._fail()

    async def stream_completion(self, request):
        self._fail()
        yield


def _engine(monkeypatch, name, provider):
    monkeypatch.setenv("MOCK_LLM", "false")
    engine = RoutingEngine()
    others = []  # providers that were actually called

    def get(wanted):
        return provider if wanted == name else _Other(wanted, others)

    monkeypatch.setattr(engine, "get_provider", get)
    return engine, others


def _ask(model, **extra):
    return ChatRequest(model=model, messages=[{"role": "user", "content": "Hi"}], **extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cls,name,model", PROVIDERS)
async def test_a_rejected_request_is_sent_once(monkeypatch, cls, name, model, stream):
    monkeypatch.setenv("MOCK_LLM", "false")
    provider, seen = _adapter(cls, 400, {"error": {"message": "bad input"}})
    engine, others = _engine(monkeypatch, name, provider)
    route = engine.stream_request if stream else engine.route_request

    with pytest.raises(ProviderError) as error:
        await route(_ask(model, stream=stream), "r1")

    assert error.value.status_code == 400
    assert len(seen) == 1
    assert others == []


CUT_OFF = '{"city": "Pu'


@pytest.mark.parametrize("body,model", [
    ({"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "f", "arguments": CUT_OFF}}]},
        "finish_reason": "length"}]}, "gpt-6-luna"),
    ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
      "output": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": CUT_OFF}]}, "gpt-6.2-sol"),
])
@pytest.mark.asyncio
async def test_a_cut_off_tool_call_is_returned_not_retried(monkeypatch, body, model):
    monkeypatch.setenv("MOCK_LLM", "false")
    provider, seen = _adapter(OpenAIProvider, 200, body)
    tools = [{"type": "function", "function": {"name": "f"}}]

    reply = await provider.chat_completion(_ask(model, tools=tools))

    assert reply.choices[0].finish_reason == "length"
    assert reply.choices[0].message.tool_calls[0].function.arguments == CUT_OFF
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_gemini_failure_reasons_are_errors(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "false")
    body = {"candidates": [{"content": {"parts": []}, "finishReason": "MALFORMED_FUNCTION_CALL"}]}
    provider, seen = _adapter(GoogleProvider, 200, body)
    with pytest.raises(ProviderError, match="MALFORMED_FUNCTION_CALL"):
        await provider.chat_completion(_ask("gemini-3.8-flash"))
    assert len(seen) == 1

    provider, _ = _provider(GoogleProvider, _sse(body))
    with pytest.raises(ProviderError):  # before any chunk, so fallback still works
        await anext(provider.stream_completion(_ask("gemini-3.8-flash", stream=True)))


@pytest.mark.asyncio
async def test_forced_tool_choice_is_refused_where_unsupported(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "false")
    engine = RoutingEngine()
    with pytest.raises(ProviderError, match="cannot be forced"):
        await engine.route_request(_request("claude-sonnet-5-6", tool_choice="required"), "r1")


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,skipped", [({"tool_choice": "required"}, "anthropic"), ({}, "google")])
async def test_fallback_skips_models_that_cannot_take_the_request(monkeypatch, extra, skipped):
    """_request has a tool call without a Gemini signature."""
    provider, _ = _adapter(OpenAIProvider, 503, {})
    engine, others = _engine(monkeypatch, "openai", provider)

    with pytest.raises(ProviderError, match="All providers failed"):
        await engine.stream_request(_request("gpt-6.2-sol", stream=True, **extra), "r1")
    assert skipped not in others


def test_newer_name_for_the_output_cap():
    assert _ask("gpt-6-luna", max_completion_tokens=50).max_tokens == 50
