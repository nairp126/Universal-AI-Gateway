"""
Model Ensembling Service.
Executes concurrent requests against multiple frontier LLM models and uses
a voting or heuristic selection strategy to return the optimal response.
"""

import asyncio
from typing import Awaitable, Callable, List, Optional, Tuple
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.router import RoutingEngine, RoutingDecision
from app.core.logging import get_logger

logger = get_logger(__name__)

# Called once with every result, successful or not
OnComplete = Callable[[list], Awaitable[None]]

class EnsemblerError(Exception):
    """Raised when all ensemble executions fail."""
    pass

class ModelEnsembler:
    """Executes multiple LLM inferences concurrently and returns the best hit."""

    def __init__(self, routing_engine: RoutingEngine):
        self._router = routing_engine
        self._background: set = set()

    async def execute_ensemble(
        self,
        base_request: ChatRequest,
        request_id: str,
        strategy: str,
        models: List[str],
        allowed: Optional[List[str]] = None,
        on_complete: Optional[OnComplete] = None,
    ) -> Tuple[ChatResponse, RoutingDecision]:
        """
        Send the request to every model and select a winner.

        Every call that completes is billed, not only the winner, so all of them
        are passed to `on_complete`. With the "fastest" strategy the winner is
        returned at once and the others finish in the background.
        """
        if not models:
            raise ValueError("Ensemble models list cannot be empty")

        logger.info("Starting model ensemble using strategy '%s' across models: %s", strategy, models)

        extra = {"allowed": allowed} if allowed else {}
        tasks = []
        for model in models:
            cloned_req = base_request.model_copy(deep=True)
            cloned_req.model = model
            tasks.append(asyncio.create_task(
                self._router.route_request(cloned_req, request_id=request_id, **extra)
            ))

        if strategy in ("fastest", "first"):
            winner = await self._first_success(tasks, on_complete)
        else:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            valid = [r for r in results if not isinstance(r, BaseException)]
            for failed in (r for r in results if isinstance(r, BaseException)):
                logger.warning("Ensemble execution slice failed: %s", failed)
            if on_complete:
                await on_complete(results)
            if not valid:
                raise EnsemblerError("All ensembled model requests failed.")
            if strategy == "longest":
                winner = max(valid, key=lambda x: x[0].usage.completion_tokens if x[0].usage else 0)
            else:
                winner = valid[0]

        logger.info("Ensemble winner selected: %s via %s", winner[1].resolved_model, winner[1].provider)
        return winner

    async def _first_success(self, tasks, on_complete):
        pending = set(tasks)
        winner = None
        error = None
        try:
            while pending and winner is None:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        winner = winner or task.result()
                    else:
                        error = task.exception()
        finally:
            if on_complete:
                # The others are still billed, so let them finish and count them
                finisher = asyncio.create_task(self._finish(tasks, on_complete))
                self._background.add(finisher)
                finisher.add_done_callback(self._background.discard)
            else:
                for task in pending:
                    task.cancel()
        if winner is None:
            raise EnsemblerError(f"Fastest execution failed: {error}")
        return winner

    async def _finish(self, tasks, on_complete):
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await on_complete(results)
        except Exception as exc:
            logger.error("Failed to account for ensemble calls: %s", exc)

    async def wait_for_background(self) -> None:
        """Wait for calls that are still being accounted for."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
