"""Rate limits, model permissions and ensemble billing, through the real app."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import authenticate_api_key
from app.api.routes import _ensembler
from app.main import app
from app.services.budget_manager import BudgetManager
from app.services.rate_limiter import RateLimitResult


def _as_key(tenant_id, **state):
    async def override(request: Request):
        request.state.tenant_id = tenant_id
        request.state.api_key_id = "key-under-test"
        request.state.rate_limit_per_minute = 60
        for name, value in state.items():
            setattr(request.state, name, value)

    app.dependency_overrides[authenticate_api_key] = override


async def _post(**body):
    body.setdefault("messages", [{"role": "user", "content": "Hello"}])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/v1/chat/completions", json=body, headers={"Cache-Control": "no-cache"})


@pytest.fixture(autouse=True)
def _clean_overrides():
    yield
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_unknown_model_is_an_error_not_a_silent_switch():
    _as_key("t-unknown")
    response = await _post(model="gpt-4o")
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "model_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"model": "claude-opus-5-6"},
    {"model": "gpt-6-luna", "ensemble_strategy": "fastest", "ensemble_models": ["claude-opus-5-6"]},
])
async def test_key_cannot_use_a_model_it_is_not_allowed(body):
    _as_key("t-allowed", allowed_models=["gpt-6-luna"])
    response = await _post(**body)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_rate_limit_is_applied_after_authentication():
    _as_key("t-limited")
    blocked = RateLimitResult(allowed=False, remaining=0, limit=60, reset_at=0, retry_after=7)
    with patch("app.api.dependencies._rate_limiter.check_rate_limit", return_value=blocked):
        response = await _post(model="gpt-6-luna")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["fastest", "longest"])
async def test_ensemble_charges_every_model(strategy):
    _as_key(f"t-ensemble-{strategy}")
    manager = BudgetManager()

    async def spend(**body):
        before = await manager.get_tenant_spend(f"t-ensemble-{strategy}")
        response = await _post(**body)
        assert response.status_code == 200, response.text
        await _ensembler.wait_for_background()
        return await manager.get_tenant_spend(f"t-ensemble-{strategy}") - before

    one = await spend(model="gpt-6.2-sol")
    three = await spend(
        model="gpt-6.2-sol",
        ensemble_strategy=strategy,
        ensemble_models=["gpt-6.2-sol", "gpt-6.2-sol", "gpt-6.2-sol"],
    )
    assert one > Decimal("0")
    assert three == one * 3


@pytest.mark.asyncio
async def test_oversized_requests_are_refused(monkeypatch):
    from app.core.config import get_settings

    _as_key("t-large")
    monkeypatch.setattr(get_settings().security, "max_request_bytes", 200)
    response = await _post(model="gpt-6-luna", messages=[{"role": "user", "content": "x" * 500}])
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_a_key_is_hashed_once_and_a_wrong_key_still_fails(monkeypatch):
    from app.services.api_key_service import get_api_key_service

    service = get_api_key_service()
    raw = service.generate_api_key()
    stored = service.hash_api_key(raw)
    calls = []
    verify = service.verify_api_key
    monkeypatch.setattr(service, "verify_api_key", lambda *a: calls.append(a) or verify(*a))

    assert await service.verify_api_key_cached(raw, stored)
    assert await service.verify_api_key_cached(raw, stored)
    assert len(calls) == 1
    assert not await service.verify_api_key_cached(raw + "x", stored)
    # a rotated hash is checked afresh
    assert not await service.verify_api_key_cached(raw, service.hash_api_key("another"))
