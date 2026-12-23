import asyncio
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import AsyncClient, ASGITransport
from decimal import Decimal

from app.main import app
from app.services.budget_manager import (
    BudgetExceededError,
    BudgetManager,
    BudgetUnavailableError,
)
from app.api.dependencies import authenticate_api_key
from fastapi import Request

@pytest.mark.asyncio
async def test_reserve_then_settle_records_the_real_cost(mock_redis_globally):
    manager = BudgetManager()

    reservation = await manager.reserve("t1", "k1", Decimal("1.25"), key_daily_limit=Decimal("2"))
    assert await manager.get_tenant_spend("t1") == Decimal("1.25")
    assert reservation.remaining == Decimal("0.75")

    await manager.settle(reservation, Decimal("0.00000300"))
    await manager.settle(reservation, Decimal("5"))  # settling twice changes nothing
    assert await manager.get_tenant_spend("t1") == Decimal("0.00000300")


@pytest.mark.asyncio
async def test_over_limit_reserves_nothing(mock_redis_globally):
    manager = BudgetManager()

    with pytest.raises(BudgetExceededError, match="daily API key"):
        await manager.reserve("t2", "k2", Decimal("3"), key_daily_limit=Decimal("2"))
    with pytest.raises(BudgetExceededError, match="monthly tenant"):
        await manager.reserve("t2", "k2", Decimal("3"), tenant_monthly_limit=Decimal("2"))

    assert await manager.get_tenant_spend("t2") == Decimal("0")


@pytest.mark.asyncio
async def test_unreachable_redis_blocks_spending():
    broken = patch("app.services.budget_manager.get_redis", side_effect=ConnectionError("down"))
    with broken, pytest.raises(BudgetUnavailableError):
        await BudgetManager().reserve("t3", None, Decimal("0.01"))


@pytest_asyncio.fixture
async def real_redis():
    client = aioredis.Redis(host="localhost", port=6379, decode_responses=True)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip("Redis is not running")
    with patch("app.services.budget_manager.get_redis", return_value=client):
        yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_parallel_requests_cannot_overshoot(real_redis):
    """50 requests of $1 at once against a $10 limit: exactly 10 get through."""
    manager = BudgetManager()
    tenant = f"parallel-{uuid.uuid4()}"

    async def attempt():
        try:
            return await manager.reserve(tenant, "k", Decimal("1"), tenant_monthly_limit=Decimal("10"))
        except BudgetExceededError:
            return None

    held = [r for r in await asyncio.gather(*(attempt() for _ in range(50))) if r]

    assert len(held) == 10
    assert await manager.get_tenant_spend(tenant) == Decimal("10")
    keys = [c.key for c in held[0].counters]
    assert all([await real_redis.ttl(k) > 0 for k in keys])
    await real_redis.delete(*keys)


@pytest.mark.asyncio
async def test_middleware_blocks_over_budget(mock_redis_globally):
    """Test that the API returns 402 Payment Required when budget exceeded."""
    tenant_id = "test_tenant_over_budget"
    
    # Pre-load the budget over the default 100.00
    with patch("app.services.budget_manager.get_redis", return_value=mock_redis_globally):
        await BudgetManager().reserve(
            tenant_id, None, Decimal("150"), tenant_monthly_limit=Decimal("200")
        )
    
    # Mock the auth dependency to inject the test tenant
    async def override_get_current_api_key(request: Request):
        request.state.tenant_id = tenant_id
        request.state.api_key_id = "key_123"
        request.state.rate_limit_per_minute = 60
        return type("APIKey", (), {"id": "key_123", "tenant_id": tenant_id, "rate_limit_per_minute": 60})()
        
    app.dependency_overrides[authenticate_api_key] = override_get_current_api_key
    
    with patch("app.services.budget_manager.get_redis", return_value=mock_redis_globally):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            response = await ac.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-6.2-sol",
                    "messages": [{"role": "user", "content": "Hello"}],
                }
            )
    
    app.dependency_overrides.clear()
    
    assert response.status_code == 402
    assert "budget_exceeded" in response.json()["error"]["type"]

