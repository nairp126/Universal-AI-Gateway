"""Works out what a request could cost, and what it did cost."""

from decimal import Decimal
from typing import Iterable

from app.schemas.chat import ChatRequest
from app.services.cost_calculator import calculate_request_cost
from app.services.token_counter import count_request_tokens

# Local token counts are approximate for non-OpenAI models, so leave headroom
_INPUT_MARGIN = 1.25
_INPUT_PADDING = 100


def estimate_input_tokens(request: ChatRequest) -> int:
    return int(count_request_tokens(request) * _INPUT_MARGIN) + _INPUT_PADDING


def cost_of(model: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    return Decimal(str(calculate_request_cost(model, usage)["cost_usd"]))


def worst_case_cost(models: Iterable[str], input_tokens: int, max_tokens: int) -> Decimal:
    """The most one call could cost if it ran on the dearest of `models`."""
    return max((cost_of(m, input_tokens, max_tokens) for m in models), default=Decimal("0"))
