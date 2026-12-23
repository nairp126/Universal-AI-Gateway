"""A deployment with one provider key must work without calling the others."""

import pytest

from app.core.config import get_settings
from app.providers.base import ProviderError
from app.schemas.chat import ChatRequest
from app.services.router import RoutingEngine


@pytest.fixture
def gemini_only(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "false")
    settings = get_settings()
    monkeypatch.setattr(settings, "mock_llm", False)
    for name in ("openai_api_key", "anthropic_api_key", "aws_access_key_id", "aws_secret_access_key"):
        monkeypatch.setattr(settings.providers, name, None)
    monkeypatch.setattr(settings.providers, "google_api_key", "key")
    engine = RoutingEngine()
    monkeypatch.setattr(engine.get_provider("bedrock"), "_chain_credentials", False)
    return engine


def test_auto_picks_the_configured_provider(gemini_only):
    assert gemini_only.resolve_provider("auto")[:2] == ("gemini-3.8-flash", "google")
    assert gemini_only.candidate_models("auto") == ["gemini-3.8-flash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_model_without_credentials_says_so(gemini_only, stream):
    request = ChatRequest(model="gpt-6-luna", stream=stream, messages=[{"role": "user", "content": "Hi"}])
    route = gemini_only.stream_request if stream else gemini_only.route_request

    with pytest.raises(ProviderError, match="No credentials are configured for openai"):
        await route(request, "r1")
