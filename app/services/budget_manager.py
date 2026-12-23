"""
Spending limits, enforced in Redis.

A request reserves its worst-case cost before any provider is called, and the
reservation is corrected to the real cost afterwards. Checking and reserving
happen in one Lua script, so parallel requests cannot overshoot a limit.

Two limits apply, each reset by moving to a new Redis key:
- per API key, per UTC day
- per tenant, per UTC calendar month

If the gateway dies mid-request the reservation stays counted, which errs on the
side of spending too little rather than too much.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from typing import List, Optional

from app.cache.redis import get_redis
from app.core.config import get_settings
from app.core.logging import get_logger
from app.services.notifier import get_notifier

logger = get_logger(__name__)

# Money is stored as whole units of $0.00000001, so sums stay exact
_UNIT = Decimal("0.00000001")
_DAY_TTL = 3 * 24 * 3600
_MONTH_TTL = 63 * 24 * 3600

# KEYS: counters. ARGV: amount, then (limit, ttl) per key; limit -1 is unlimited.
_RESERVE = """
local amount = tonumber(ARGV[1])
for i, key in ipairs(KEYS) do
  local limit = tonumber(ARGV[i * 2])
  if limit >= 0 and tonumber(redis.call('GET', key) or '0') + amount > limit then
    return {0, i}
  end
end
local result = {1}
for i, key in ipairs(KEYS) do
  result[i + 1] = redis.call('INCRBY', key, ARGV[1])
  redis.call('EXPIRE', key, ARGV[i * 2 + 1])
end
return result
"""


class BudgetExceededError(Exception):
    """The request would take spending over a limit."""


class BudgetUnavailableError(Exception):
    """Spending cannot be checked, so the request must not run."""


@dataclass
class _Counter:
    key: str
    limit: Optional[Decimal]
    ttl: int
    label: str


@dataclass
class Reservation:
    tenant_id: str
    amount: int
    counters: List[_Counter] = field(default_factory=list)
    remaining: Optional[Decimal] = None
    settled: bool = False


def _to_units(value: Decimal) -> int:
    return int((Decimal(value) / _UNIT).to_integral_value(rounding=ROUND_CEILING))


class BudgetManager:
    """Reserves and settles spending for tenants and API keys."""

    def __init__(self):
        self.default_budget = Decimal(str(get_settings().budget.default_monthly_budget))

    @staticmethod
    def _tenant_key(tenant_id) -> str:
        return f"budget:tenant:{tenant_id}:{datetime.now(timezone.utc):%Y-%m}"

    @staticmethod
    def _api_key_key(api_key_id) -> str:
        return f"budget:key:{api_key_id}:{datetime.now(timezone.utc):%Y-%m-%d}"

    async def reserve(
        self,
        tenant_id,
        api_key_id,
        estimate: Decimal,
        key_daily_limit: Optional[Decimal] = None,
        tenant_monthly_limit: Optional[Decimal] = None,
    ) -> Reservation:
        """
        Reserve `estimate` dollars against both limits, or against neither.

        Raises:
            BudgetExceededError: a limit would be passed.
            BudgetUnavailableError: Redis cannot be reached.
        """
        tenant_limit = self.default_budget if tenant_monthly_limit is None else Decimal(str(tenant_monthly_limit))
        counters = [_Counter(self._tenant_key(tenant_id), tenant_limit, _MONTH_TTL, "monthly tenant")]
        if api_key_id is not None:
            limit = None if key_daily_limit is None else Decimal(str(key_daily_limit))
            counters.append(_Counter(self._api_key_key(api_key_id), limit, _DAY_TTL, "daily API key"))

        amount = _to_units(estimate)
        args = [amount]
        for counter in counters:
            args += [-1 if counter.limit is None else _to_units(counter.limit), counter.ttl]

        try:
            result = await get_redis().eval(_RESERVE, len(counters), *[c.key for c in counters], *args)
        except Exception as exc:
            logger.error("Budget check failed for tenant %s: %s", tenant_id, str(exc))
            raise BudgetUnavailableError("Spending limits cannot be checked right now") from exc

        if result[0] == 0:
            counter = counters[result[1] - 1]
            await self._alert(tenant_id, "BUDGET_EXCEEDED", counter)
            raise BudgetExceededError(
                f"This request could cost up to ${estimate:.4f}, which would pass the "
                f"{counter.label} limit of ${counter.limit:.2f}. "
                "A smaller max_tokens reserves less."
            )

        reservation = Reservation(tenant_id=str(tenant_id), amount=amount, counters=counters)
        left = []
        for counter, total in zip(counters, result[1:]):
            if counter.limit is None:
                continue
            limit = _to_units(counter.limit)
            left.append(limit - int(total))
            if int(total) - amount <= limit * 0.8 < int(total):
                await self._alert(tenant_id, "BUDGET_WARNING", counter)
        if left:
            reservation.remaining = max(0, min(left)) * _UNIT
        return reservation

    async def settle(self, reservation: Optional[Reservation], actual: Decimal) -> None:
        """Replace a reservation with the real cost. Safe to call twice."""
        if reservation is None or reservation.settled:
            return
        reservation.settled = True
        difference = _to_units(actual) - reservation.amount
        if difference == 0:
            return
        try:
            redis = get_redis()
            for counter in reservation.counters:
                await redis.incrby(counter.key, difference)
        except Exception as exc:
            # The reservation stays counted, which over-states spending
            logger.error("Failed to settle budget for tenant %s: %s", reservation.tenant_id, str(exc))

    async def get_tenant_spend(self, tenant_id) -> Decimal:
        """This month's spend, including amounts reserved by running requests."""
        value = await get_redis().get(self._tenant_key(tenant_id))
        return int(value or 0) * _UNIT

    async def _alert(self, tenant_id, event: str, counter: _Counter) -> None:
        message = (
            f"Tenant {tenant_id} reached the {counter.label} limit of ${counter.limit:.2f}"
            if event == "BUDGET_EXCEEDED"
            else f"Tenant {tenant_id} passed 80% of the {counter.label} limit of ${counter.limit:.2f}"
        )
        logger.warning(message)
        try:
            await get_notifier().notify(event, message, {"tenant_id": str(tenant_id), "limit": float(counter.limit)})
        except Exception as exc:
            logger.error("Budget alert failed: %s", str(exc))
