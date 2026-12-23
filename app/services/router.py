"""
Request routing engine.
Routes chat requests to the appropriate provider adapter based on
model name, with fallback chain support.

Supports Requirements 4.1–4.5.
"""

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from collections import deque

import httpx

from app.providers.content import unpack_signature
from app.providers.base import (
    ProviderAdapter,
    ProviderError,
    ProviderTimeoutError,
    MODEL_PROVIDER_MAP,
    get_provider_for_model,
)
from app.providers.openai_provider import OpenAIProvider
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.bedrock_provider import BedrockProvider
from app.providers.google_provider import GoogleProvider
from app.core.config import get_settings
from app.schemas.chat import ChatRequest

logger = logging.getLogger(__name__)

# Provider responses that mean the request itself is wrong
_CLIENT_ERRORS = {400, 413, 422}


# These answer 400 to a tool_choice that forces a tool call
_NO_FORCED_TOOLS = {"claude-opus-5-6", "claude-sonnet-5-6", "bedrock/claude-sonnet-5-6"}


def _forced_tool_refused(model: str, request: ChatRequest) -> bool:
    forced = request.tool_choice == "required" or isinstance(request.tool_choice, dict)
    return forced and bool(request.tools) and model in _NO_FORCED_TOOLS


def _can_fall_back_to(model: str, request: ChatRequest) -> bool:
    if _forced_tool_refused(model, request):
        return False
    # Gemini wants back the signature it put on each tool call, and calls made by
    # another model have none
    if model.startswith("gemini"):
        return all(unpack_signature(c.id) for m in request.messages for c in m.tool_calls or [])
    return True


def _reject_forced_tool(model: str, request: ChatRequest, provider: str) -> None:
    if _forced_tool_refused(model, request):
        raise ProviderError(
            message=f"{model} cannot be forced to call a tool. Use tool_choice 'auto' or another model.",
            provider=provider,
            status_code=400,
        )


class UnknownModelError(ValueError):
    """The requested model is not one the gateway serves."""


# Default model when no model is specified (Requirement 4.2)
DEFAULT_MODEL = "gpt-6.2-sol"

# Fallback chains: if the primary provider fails, try these in order (Requirement 4.3)
FALLBACK_CHAINS: Dict[str, List[str]] = {
    "openai": ["anthropic", "google", "bedrock"],
    "anthropic": ["openai", "google", "bedrock"],
    "google": ["openai", "anthropic", "bedrock"],
    "bedrock": ["openai", "anthropic", "google"],
}

# Default model per provider (used during fallback)
PROVIDER_DEFAULT_MODELS: Dict[str, str] = {
    "openai": "gpt-6.2-sol",
    "anthropic": "claude-sonnet-5-6",
    "google": "gemini-3.8-flash",
    "bedrock": "bedrock/claude-sonnet-5-6",
}


@dataclass
class RoutingDecision:
    """Records the reasoning behind a routing decision."""
    request_id: str
    original_model: str
    resolved_model: str
    provider: str
    reason: str
    fallback_attempted: bool = False
    fallback_providers: List[str] = field(default_factory=list)
    latency_ms: float = 0.0
    success: bool = True
    error: Optional[str] = None
    timed_out: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "original_model": self.original_model,
            "resolved_model": self.resolved_model,
            "provider": self.provider,
            "reason": self.reason,
            "fallback_attempted": self.fallback_attempted,
            "fallback_providers": self.fallback_providers,
            "latency_ms": round(self.latency_ms, 2),
            "success": self.success,
            "error": self.error,
        }


async def _resume(first, stream):
    """The stream again, including the chunk already taken from it."""
    try:
        if first is not None:
            yield first
        async for chunk in stream:
            yield chunk
    finally:
        await stream.aclose()


class RoutingEngine:
    """
    Routes chat requests to the correct provider adapter.

    Supports:
    - Explicit model selection → provider lookup  (Req 4.1)
    - Default model when none specified            (Req 4.2)
    - Fallback chains on provider failure           (Req 4.3)
    - Routing decision logging                      (Req 4.4)
    - Routing metadata in responses                 (Req 4.5)
    """

    def __init__(self):
        self._providers: Dict[str, ProviderAdapter] = {}
        self._decisions = deque(maxlen=1000)
        self._init_providers()
        default = get_settings().providers.default_model
        if default not in MODEL_PROVIDER_MAP:
            raise ValueError(f"DEFAULT_MODEL '{default}' is not a model the gateway serves")

    def _init_providers(self):
        """Lazily initialise provider adapters."""
        try:
            self._providers["openai"] = OpenAIProvider()
        except Exception as e:
            logger.warning("Failed to init OpenAI provider: %s", e)
        try:
            self._providers["anthropic"] = AnthropicProvider()
        except Exception as e:
            logger.warning("Failed to init Anthropic provider: %s", e)
        try:
            self._providers["bedrock"] = BedrockProvider()
        except Exception as e:
            logger.warning("Failed to init Bedrock provider: %s", e)
        try:
            self._providers["google"] = GoogleProvider()
        except Exception as e:
            logger.warning("Failed to init Google provider: %s", e)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def close_clients(self):
        """Close all provider HTTP clients."""
        for provider in self._providers.values():
            if hasattr(provider, '_client'):
                try:
                    await provider._client.aclose()
                except Exception as e:
                    logger.warning("Error closing provider %s: %s", provider.provider_name, e)

    def is_configured(self, provider_name: str) -> bool:
        """Whether there are credentials to call this provider with."""
        if get_settings().mock_llm or os.getenv("MOCK_LLM", "false").lower() == "true":
            return True
        check = getattr(self.get_provider(provider_name), "is_configured", None)
        return check is None or check()

    def _require_credentials(self, model: str, provider_name: str) -> None:
        if not self.is_configured(provider_name):
            raise ProviderError(
                message=f"No credentials are configured for {provider_name}, which serves {model}",
                provider=provider_name,
                status_code=400,
            )

    def resolve_provider(self, model: Optional[str]) -> tuple:
        """
        Determine which provider and model to use.

        Args:
            model: Model name from the request. None, "" and "auto" mean the default.

        Returns:
            (resolved_model, provider_name, reason)

        Raises:
            UnknownModelError: the model is not one the gateway serves.
        """
        if not model or model == "auto":
            default = get_settings().providers.default_model
            provider_name = get_provider_for_model(default)
            if not self.is_configured(provider_name):
                # "auto" means whichever provider there is a key for
                for other in self.get_fallback_chain(provider_name):
                    if self.is_configured(other):
                        return PROVIDER_DEFAULT_MODELS[other], other, "default_model"
            return default, provider_name, "default_model"

        provider_name = get_provider_for_model(model)
        if provider_name:
            return model, provider_name, "explicit_model"

        raise UnknownModelError(
            f"Unknown model '{model}'. Available: {', '.join(sorted(MODEL_PROVIDER_MAP))}, or 'auto'."
        )

    def candidate_models(self, model: Optional[str], allowed: Optional[List[str]] = None) -> List[str]:
        """The requested model followed by every model it could fail over to."""
        resolved, provider_name, _ = self.resolve_provider(model)
        fallbacks = [
            PROVIDER_DEFAULT_MODELS[name]
            for name in self.get_fallback_chain(provider_name)
            if name in PROVIDER_DEFAULT_MODELS and self.is_configured(name)
        ]
        return [resolved] + [m for m in fallbacks if not allowed or m in allowed]

    def get_provider(self, provider_name: str) -> Optional[ProviderAdapter]:
        """Get an initialised provider adapter by name."""
        return self._providers.get(provider_name)

    def get_fallback_chain(self, provider_name: str) -> List[str]:
        """Get the ordered fallback providers for a given primary provider."""
        return FALLBACK_CHAINS.get(provider_name, [])

    async def route_request(
        self,
        request: ChatRequest,
        request_id: Optional[str] = None,
        allowed: Optional[List[str]] = None,
    ) -> tuple:
        """
        Route a request to the appropriate provider, with fallback.

        Returns:
            (ChatResponse, RoutingDecision)

        Raises:
            ProviderError: If all providers in the chain fail.
        """
        request_id = request_id or str(uuid.uuid4())
        start = time.time()

        # Resolve model → provider
        resolved_model, provider_name, reason = self.resolve_provider(request.model)

        # Build the request with the resolved model
        routed_request = request.model_copy(update={"model": resolved_model})

        _reject_forced_tool(resolved_model, request, provider_name)
        self._require_credentials(resolved_model, provider_name)

        decision = RoutingDecision(
            request_id=request_id,
            original_model=request.model or "",
            resolved_model=resolved_model,
            provider=provider_name,
            reason=reason,
        )

        # Try primary provider
        provider = self.get_provider(provider_name)
        if provider:
            try:
                response = await provider.chat_completion(routed_request)
                decision.latency_ms = (time.time() - start) * 1000
                decision.success = True
                self._record_decision(decision)
                return response, decision
            except (ProviderError, httpx.HTTPError) as exc:
                logger.warning(
                    "Primary provider %s failed for %s: %s",
                    provider_name, resolved_model, exc,
                )
                if getattr(exc, "status_code", None) in _CLIENT_ERRORS:
                    raise  # another provider would reject it too
                decision.error = str(exc)
                if isinstance(exc, ProviderTimeoutError):
                    decision.timed_out.append(resolved_model)

        # Fallback chain (Requirement 4.3)
        fallback_chain = self.get_fallback_chain(provider_name)
        decision.fallback_attempted = True
        decision.fallback_providers = fallback_chain

        for fb_provider_name in fallback_chain:
            fb_provider = self.get_provider(fb_provider_name)
            if not fb_provider:
                continue

            # Use the fallback provider's default model
            fb_model = PROVIDER_DEFAULT_MODELS.get(fb_provider_name)
            if not fb_model or (allowed and fb_model not in allowed) \
                    or not _can_fall_back_to(fb_model, request) \
                    or not self.is_configured(fb_provider_name):
                continue

            fb_request = request.model_copy(update={"model": fb_model})

            try:
                response = await fb_provider.chat_completion(fb_request)
                decision.provider = fb_provider_name
                decision.resolved_model = fb_model
                decision.reason = f"fallback_from_{provider_name}"
                decision.latency_ms = (time.time() - start) * 1000
                decision.success = True
                self._record_decision(decision)
                return response, decision
            except (ProviderError, httpx.HTTPError) as exc:
                logger.warning(
                    "Fallback provider %s failed: %s", fb_provider_name, exc,
                )
                if isinstance(exc, ProviderTimeoutError):
                    decision.timed_out.append(fb_model)
                continue

        # All providers failed
        decision.latency_ms = (time.time() - start) * 1000
        decision.success = False
        self._record_decision(decision)

        failure = ProviderError(
            message=f"All providers failed for model {resolved_model}",
            provider=provider_name,
            status_code=503,
        )
        failure.timed_out = decision.timed_out  # these may still be billed
        raise failure

    async def stream_request(
        self, request: ChatRequest, request_id: str, allowed: Optional[List[str]] = None
    ) -> Tuple[Any, RoutingDecision]:
        """
        Route a streaming request, failing over until a provider starts to answer.

        Once the first chunk has arrived the choice is final, because the client
        has to receive one model's answer from start to finish.
        """
        # Mock LLM (Requirement 3.3) for testing
        if os.getenv("MOCK_LLM", "false").lower() == "true":
            decision = RoutingDecision(
                request_id=request_id,
                provider="mock",
                original_model=request.model,
                resolved_model=request.model,
                success=True,
                reason="mock_mode_streaming"
            )
            
            async def mock_generator():
                yield 'data: {"id": "mock-stream", "choices": [{"delta": {"role": "assistant", "content": "[MOCK] "}, "index": 0}]}\n\n'
                yield 'data: {"id": "mock-stream", "choices": [{"delta": {"content": "Streaming "}, "index": 0}]}\n\n'
                yield 'data: {"id": "mock-stream", "choices": [{"delta": {"content": "Response"}, "index": 0}]}\n\n'
                yield 'data: [DONE]\n\n'
                
            self._record_decision(decision)
            return mock_generator(), decision

        resolved_model, provider_name, reason = self.resolve_provider(request.model)
        decision = RoutingDecision(
            request_id=request_id,
            provider=provider_name,
            original_model=request.model or "",
            resolved_model=resolved_model,
            reason=reason,
        )

        _reject_forced_tool(resolved_model, request, provider_name)
        self._require_credentials(resolved_model, provider_name)

        candidates = [(provider_name, resolved_model)] + [
            (name, PROVIDER_DEFAULT_MODELS[name])
            for name in self.get_fallback_chain(provider_name)
            if name in PROVIDER_DEFAULT_MODELS
            and (not allowed or PROVIDER_DEFAULT_MODELS[name] in allowed)
            and _can_fall_back_to(PROVIDER_DEFAULT_MODELS[name], request)
            and self.is_configured(name)
        ]
        for index, (name, model) in enumerate(candidates):
            provider = self.get_provider(name)
            if not provider:
                continue
            if index:
                decision.fallback_attempted = True
                decision.fallback_providers.append(name)

            # stream_completion is an async generator, so it is not awaited.
            stream = provider.stream_completion(request.model_copy(update={"model": model}))
            try:
                first = await anext(stream, None)
            except (ProviderError, httpx.HTTPError) as exc:
                logger.warning("Provider %s could not start a stream for %s: %s", name, model, exc)
                if not index and getattr(exc, "status_code", None) in _CLIENT_ERRORS:
                    raise  # another provider would reject it too
                decision.error = str(exc)
                if isinstance(exc, (ProviderTimeoutError, httpx.ReadTimeout)):
                    decision.timed_out.append(model)
                continue

            decision.provider = name
            decision.resolved_model = model
            if index:
                decision.reason = f"fallback_from_{provider_name}"
            self._record_decision(decision)
            return _resume(first, stream), decision

        decision.success = False
        self._record_decision(decision)
        failure = ProviderError(
            message=f"All providers failed for model {resolved_model}",
            provider=provider_name,
            status_code=503,
        )
        failure.timed_out = decision.timed_out  # these may still be billed
        raise failure

    # ------------------------------------------------------------------
    # Decision logging (Requirement 4.4)
    # ------------------------------------------------------------------

    def _record_decision(self, decision: RoutingDecision):
        """Log and store the routing decision."""
        self._decisions.append(decision)
        logger.info(
            "Routing decision: model=%s provider=%s reason=%s fallback=%s success=%s latency=%.1fms",
            decision.resolved_model,
            decision.provider,
            decision.reason,
            decision.fallback_attempted,
            decision.success,
            decision.latency_ms,
        )

    def get_recent_decisions(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Return recent routing decisions for analytics."""
        decisions_list = list(self._decisions)
        return [d.to_dict() for d in decisions_list[-limit:]]

    def get_routing_stats(self) -> Dict[str, Any]:
        """Aggregate routing statistics."""
        if not self._decisions:
            return {"total": 0, "success_rate": 0.0, "fallback_rate": 0.0}

        total = len(self._decisions)
        successes = sum(1 for d in self._decisions if d.success)
        fallbacks = sum(1 for d in self._decisions if d.fallback_attempted)

        return {
            "total": total,
            "success_rate": round(successes / total, 4),
            "fallback_rate": round(fallbacks / total, 4),
            "avg_latency_ms": round(
                sum(d.latency_ms for d in self._decisions) / total, 2
            ),
        }
