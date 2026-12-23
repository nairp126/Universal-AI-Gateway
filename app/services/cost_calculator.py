"""
Cost calculation service.
Calculates per-request costs based on provider pricing.
Supports Requirements 9.3, 9.5, 9.6.
"""

import logging
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# Pricing per 1M tokens (input / output) in USD, from the providers' pricing
# pages on 2026-12-23. Check them before relying on these figures.
#   long_above:   prompts over this many tokens pay long_input / long_output
#   from, then:   a published price change and the prices after it
# Cached-input discounts and regional surcharges are not modelled.
def _price(input_price: str, output_price: str, **extra) -> dict:
    return {"input": Decimal(input_price), "output": Decimal(output_price), **extra}


def _long(above: int, input_price: str, output_price: str) -> dict:
    return {"long_above": above, "long_input": Decimal(input_price), "long_output": Decimal(output_price)}


_HAIKU = _price("0.10", "0.50", **_long(100_000, "0.50", "2.50"))

PROVIDER_PRICING: Dict[str, dict] = {
    "gpt-6.2-astra": _price("8.00", "40.00", **_long(272_000, "16.00", "60.00")),
    "gpt-6.2-sol": _price("2.00", "10.00", **_long(272_000, "4.00", "15.00")),
    "gpt-6-luna": _price("0.10", "0.50", **_long(272_000, "0.20", "0.75")),
    "claude-opus-5-6": _price("4.00", "20.00"),
    "claude-sonnet-5-6": _price("2.00", "10.00"),
    "claude-haiku-5-5": _HAIKU,
    # AWS did not show these prices; assumed equal to Anthropic's own
    "bedrock/claude-sonnet-5-6": _price("2.00", "10.00"),
    "bedrock/claude-haiku-5-5": _HAIKU,
    "gemini-3.8-flash": _price(
        "0.75", "3.75", **{"from": date(2027, 1, 1), "then": _price("1.50", "7.50")}
    ),
    "gemini-3.5-flash-lite": _price("0.30", "2.50"),
}

ONE_MILLION = Decimal("1000000")


def calculate_cost(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> Decimal:
    """
    Calculate the cost for a request based on token counts.

    Args:
        model: Model name.
        prompt_tokens: Number of input tokens.
        completion_tokens: Number of output tokens.

    Returns:
        Cost in USD as a Decimal, rounded to 8 decimal places.
    """
    pricing = PROVIDER_PRICING.get(model)
    if not pricing:
        logger.warning("No pricing data for model '%s'; cost will be 0", model)
        return Decimal("0")

    if "from" in pricing and date.today() >= pricing["from"]:
        pricing = pricing["then"]
    input_price, output_price = pricing["input"], pricing["output"]
    if "long_above" in pricing and prompt_tokens > pricing["long_above"]:
        input_price, output_price = pricing["long_input"], pricing["long_output"]

    input_cost = (Decimal(prompt_tokens) / ONE_MILLION) * input_price
    output_cost = (Decimal(completion_tokens) / ONE_MILLION) * output_price
    total = (input_cost + output_cost).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)

    return total


def calculate_request_cost(
    model: str,
    token_usage: Dict[str, int],
) -> Dict[str, any]:
    """
    Calculate cost from a token usage dict.

    Args:
        model: Model name.
        token_usage: Dict with prompt_tokens, completion_tokens, total_tokens.

    Returns:
        Dict with cost_usd, model, and token breakdown.
    """
    prompt = token_usage.get("prompt_tokens", 0)
    completion = token_usage.get("completion_tokens", 0)
    cost = calculate_cost(model, prompt, completion)

    return {
        "model": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": token_usage.get("total_tokens", prompt + completion),
        "cost_usd": cost,
    }


def get_model_pricing(model: str) -> Optional[Dict[str, Decimal]]:
    """Get the pricing info for a model, or None if unknown."""
    return PROVIDER_PRICING.get(model)


def get_all_pricing() -> Dict[str, Dict[str, Decimal]]:
    """Return the full pricing table (useful for admin endpoints)."""
    return dict(PROVIDER_PRICING)
