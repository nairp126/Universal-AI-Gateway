"""
Main API routes — /v1/chat/completions endpoint.
Supports Requirements 1.1, 1.3, 1.4, 1.5, 4.5, 5.1–5.5, 7.3, 9.5.
"""

import json
import logging
import time
import uuid
from decimal import Decimal
from typing import Optional

import anyio
from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.error_handler import (
    ERROR_TYPES,
    build_error_response,
    generate_correlation_id,
    provider_error,
)
from app.services.token_counter import count_request_tokens, extract_response_tokens
from app.services.cost_calculator import calculate_request_cost
from app.services.metrics import metrics
from app.services.request_logger import RequestLogger
from app.services.router import RoutingEngine, UnknownModelError
from app.services.ensembler import ModelEnsembler
from app.cache.cache_manager import CacheManager, generate_cache_key
from app.services.budget_manager import BudgetManager, BudgetExceededError, BudgetUnavailableError
from app.services.spending import cost_of, estimate_input_tokens, worst_case_cost
from app.providers.base import ProviderError
from app.services.prompt_safety import PromptSafetyScrubber, SecurityPolicyViolation
from app.core.tracing import get_tracer
from app.core.config import get_settings
from app.services.pii_redactor import redact_pii

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Chat"])
request_logger = RequestLogger()
tracer = get_tracer(__name__)

# Singleton routing engine — created once, reused across requests (R2-2)
_routing_engine = RoutingEngine()

# Singleton model ensembler
_ensembler = ModelEnsembler(_routing_engine)

# Singleton cache manager (R2-3)
_cache = CacheManager()

# Singleton budget manager
_budget_manager = BudgetManager()


async def close_router_clients():
    """Close HTTP clients initialized in the router."""
    await _ensembler.wait_for_background()  # they still need the clients
    if _routing_engine:
        await _routing_engine.close_clients()
    try:
        from app.services.embeddings import close_embeddings_client
        await close_embeddings_client()
    except Exception as e:
        logger.warning("Failed to close embeddings client: %s", e)


# Required response headers (Requirements 4.5, 5.5, 7.3)
GATEWAY_HEADERS = {
    "X-Request-ID",
    "X-Provider",
    "X-Cache-Status",
    "X-Response-Time-Ms",
}


@router.post(
    "/chat/completions",
    response_model=ChatResponse,
    responses={
        200: {
            "headers": {
                "X-Request-ID": {"description": "Unique request ID", "schema": {"type": "string"}},
                "X-Provider": {"description": "Provider that handled the request", "schema": {"type": "string"}},
                "X-Cache-Status": {"description": "HIT, MISS, or BYPASS", "schema": {"type": "string"}},
                "X-Response-Time-Ms": {"description": "Gateway latency", "schema": {"type": "string"}},
                "X-Correlation-ID": {"description": "Tracing ID", "schema": {"type": "string"}},
                "X-Tenant-Budget-Remaining": {"description": "Remaining budget (optional)", "schema": {"type": "string"}},
            }
        },
        402: {"description": "Budget Exceeded"},
        403: {"description": "Security Policy Violation"},
    }
)
async def chat_completions(
    chat_request: ChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """
    OpenAI-compatible chat completions endpoint (Requirement 1.1).

    Integrates routing, token counting, cost calculation,
    caching, and returns standardized response with required headers.
    """
    # The middleware sends its own ID back as X-Request-ID, so the log must use it
    assigned = getattr(request.state, "request_id", None)
    request_id = assigned if isinstance(assigned, str) else str(uuid.uuid4())
    correlation_id = generate_correlation_id()
    start_time = time.time()

    tenant_id = getattr(request.state, "tenant_id", None)
    api_key_id = getattr(request.state, "api_key_id", None)
    allowed = getattr(request.state, "allowed_models", None) or None
    settings = get_settings()

    def reject(error_type: str, message: str) -> JSONResponse:
        err = build_error_response(error_type, message, correlation_id)
        return JSONResponse(
            status_code=ERROR_TYPES[error_type],
            headers={"X-Correlation-ID": correlation_id},
            content=err.model_dump(),
        )

    # 1. The model must exist and the key must be allowed to use it
    ensemble = bool(
        chat_request.ensemble_strategy and chat_request.ensemble_models and not chat_request.stream
    )
    try:
        chat_request.model = _routing_engine.resolve_provider(chat_request.model)[0]
        requested = [chat_request.model]
        if ensemble:
            chat_request.ensemble_models = [
                _routing_engine.resolve_provider(m)[0] for m in chat_request.ensemble_models
            ]
            requested = chat_request.ensemble_models
    except UnknownModelError as e:
        return reject("model_not_found", str(e))
    if allowed:
        refused = sorted({m for m in requested if m not in allowed})
        if refused:
            return reject("authorization_error", f"This API key may not use: {', '.join(refused)}")

    # 2. Prompt Injection Safety Scrubbing
    try:
        PromptSafetyScrubber.verify_safety(chat_request)
    except SecurityPolicyViolation as e:
        logger.warning(
            "Prompt Injection blocked [%s]: %s (pattern matched: '%s')",
            correlation_id, e, e.matched_pattern
        )
        err = build_error_response("policy_violation", str(e), correlation_id).model_dump()
        err["error"]["matched_pattern"] = e.matched_pattern
        return JSONResponse(
            status_code=403,
            headers={"X-Correlation-ID": correlation_id},
            content=err,
        )

    # 3. PII Redaction
    if settings.logging.log_pii_redaction:
        for message in chat_request.messages:
            if isinstance(message.content, str):
                message.content = redact_pii(message.content)
                continue
            for part in message.content or []:
                if part.type == "text":
                    part.text = redact_pii(part.text)

    # Every call has an output cap, which also bounds what it can cost
    if chat_request.max_tokens is None:
        chat_request.max_tokens = settings.budget.default_max_output_tokens

    reservation = None

    async def reserve(estimate: Decimal):
        if not tenant_id:
            return None
        return await _budget_manager.reserve(
            tenant_id,
            api_key_id,
            estimate,
            key_daily_limit=getattr(request.state, "daily_cost_limit", None),
            tenant_monthly_limit=getattr(request.state, "monthly_cost_limit", None),
        )

    try:
        # --- Cache lookup (Requirement 5.1–5.5) ---
        cache_status = "BYPASS"
        cache_key = None
        namespace = str(tenant_id or "")
        if not chat_request.stream:
            if CacheManager.should_bypass(dict(request.headers)):
                _cache.record_bypass()
            else:
                cache_status = "MISS"
                cache_key = generate_cache_key(chat_request, namespace)
                with tracer.start_as_current_span("cache_lookup", attributes={"cache.key": cache_key}):
                    try:
                        cached_response = await _cache.get(
                            cache_key, request=chat_request, namespace=namespace
                        )
                    except Exception:
                        cached_response = None

                if cached_response:
                    latency_ms = (time.time() - start_time) * 1000
                    metrics.record_request("cache", latency_ms)
                    metrics.record_cache(hit=True)
                    response_data = cached_response.model_dump()
                    response_data["gateway_metadata"] = {
                        "request_id": request_id,
                        "cache_status": "HIT",
                        "latency_ms": round(latency_ms, 2),
                    }
                    return JSONResponse(
                        content=response_data,
                        headers={
                            "X-Request-ID": request_id,
                            "X-Cache-Status": "HIT",
                            "X-Response-Time-Ms": str(round(latency_ms, 2)),
                            "X-Correlation-ID": correlation_id,
                        },
                    )

        # --- Reserve the worst case before anything is spent ---
        with tracer.start_as_current_span("count_request_tokens"):
            input_tokens = estimate_input_tokens(chat_request)
        models = chat_request.ensemble_models if ensemble else [chat_request.model]
        estimate = sum(
            (
                worst_case_cost(
                    _routing_engine.candidate_models(m, allowed), input_tokens, chat_request.max_tokens
                )
                for m in models
            ),
            Decimal("0"),
        )
        reservation = await reserve(estimate)

        def unreported_cost(timed_out) -> Decimal:
            """A timed-out call may still be billed, so count it in full."""
            return sum(
                (cost_of(m, input_tokens, chat_request.max_tokens) for m in timed_out),
                Decimal("0"),
            )

        # Check if streaming is requested (Requirement 1.4)
        if chat_request.stream:
            response = await _handle_streaming(
                chat_request, request_id, correlation_id, start_time, db, tenant_id,
                api_key_id=api_key_id, reservation=reservation, allowed=allowed,
                input_estimate=input_tokens,
            )
            reservation = None  # the stream settles it
            return response

        async def log_call(log_id, model, provider, tokens, cost, latency_ms):
            metrics.record_cost(float(cost))
            metrics.record_tokens(tokens["prompt_tokens"], tokens["completion_tokens"])
            await request_logger.log_request_async(
                db=db,
                request_id=log_id,
                model=model,
                provider=provider,
                prompt_tokens=tokens["prompt_tokens"],
                completion_tokens=tokens["completion_tokens"],
                total_tokens=tokens["total_tokens"],
                latency_ms=latency_ms,
                cost_usd=cost,
                cache_status=cache_status,
                api_key_id=api_key_id,
                tenant_id=tenant_id,
            )

        async def account_ensemble(results, held=reservation):
            """Bill every model that ran, not only the winner."""
            total = Decimal("0")
            calls = []
            for result in results:
                if isinstance(result, BaseException):
                    total += unreported_cost(getattr(result, "timed_out", []))
                    continue
                answer, route = result
                tokens = extract_response_tokens(answer)
                cost = cost_of(route.resolved_model, tokens["prompt_tokens"], tokens["completion_tokens"])
                total += cost + unreported_cost(route.timed_out)
                calls.append((route, tokens, cost))
            await _budget_manager.settle(held, total)
            for route, tokens, cost in calls:
                await log_call(
                    str(uuid.uuid4()), route.resolved_model, route.provider, tokens, cost,
                    (time.time() - start_time) * 1000,
                )

        # Route to provider using singleton engine (R2-2) or run Ensembler
        with tracer.start_as_current_span("provider_invoke") as provider_span:
            if ensemble:
                reservation = None  # account_ensemble settles it
                response, decision = await _ensembler.execute_ensemble(
                    chat_request,
                    request_id,
                    chat_request.ensemble_strategy,
                    chat_request.ensemble_models,
                    allowed=allowed,
                    on_complete=account_ensemble,
                )
            else:
                response, decision = await _routing_engine.route_request(
                    chat_request, request_id=request_id, allowed=allowed
                )

            provider_span.set_attribute("provider", decision.provider)
            provider_span.set_attribute("model", decision.resolved_model)

        # Calculate latency
        latency_ms = (time.time() - start_time) * 1000

        # Extract tokens and cost (Requirement 9.1, 9.2)
        with tracer.start_as_current_span("cost_calculation"):
            token_usage = extract_response_tokens(response)
            cost = cost_of(
                decision.resolved_model, token_usage["prompt_tokens"], token_usage["completion_tokens"]
            )

        metrics.record_request(decision.provider, latency_ms)
        metrics.record_cache(hit=False)

        headers = {
            "X-Request-ID": request_id,
            "X-Provider": decision.provider,
            "X-Cache-Status": cache_status,
            "X-Response-Time-Ms": str(round(latency_ms, 2)),
            "X-Correlation-ID": correlation_id,
        }

        if not ensemble:
            spent = cost + unreported_cost(decision.timed_out)
            if reservation:
                if reservation.remaining is not None:
                    left = reservation.remaining + estimate - spent
                    headers["X-Tenant-Budget-Remaining"] = f"{max(left, Decimal('0')):.4f}"
                await _budget_manager.settle(reservation, spent)
            await log_call(
                request_id, decision.resolved_model, decision.provider, token_usage, cost, latency_ms
            )

        # Store in cache
        # A stand-in's answer is not cached under the model that was asked for
        if cache_key and not decision.fallback_attempted:
            await _cache.set(cache_key, response, request=chat_request, namespace=namespace)

        response_data = response.model_dump()
        response_data["gateway_metadata"] = {
            "request_id": request_id,
            "routing": decision.to_dict(),
            "cost_usd": float(cost),
            "cache_status": cache_status,
            "latency_ms": round(latency_ms, 2),
        }
        return JSONResponse(content=response_data, headers=headers)

    except BudgetExceededError as e:
        return reject("budget_exceeded", str(e))
    except BudgetUnavailableError as e:
        return reject("budget_unavailable", str(e))
    except Exception as exc:
        latency_ms = (time.time() - start_time) * 1000
        logger.error(
            "Chat completion failed [%s]: %s (type: %s)", correlation_id, exc, type(exc)
        )
        # Nothing was returned, so only timed-out calls are still owed
        if reservation:
            await _budget_manager.settle(
                reservation,
                sum(
                    (cost_of(m, input_tokens, chat_request.max_tokens) for m in getattr(exc, "timed_out", [])),
                    Decimal("0"),
                ),
            )

        # Record error metrics
        metrics.record_request(
            getattr(exc, "provider", "unknown"), latency_ms, error=True
        )

        if isinstance(exc, ProviderError) and exc.status_code in (400, 413, 422):
            return reject("validation_error", str(exc))
        resp, status = provider_error(
            message=str(exc), correlation_id=correlation_id
        )
        return JSONResponse(
            status_code=status,
            content=resp.model_dump(),
            headers={
                "X-Request-ID": request_id,
                "X-Correlation-ID": correlation_id,
                "X-Response-Time-Ms": str(round(latency_ms, 2)),
            },
        )


async def _handle_streaming(
    chat_request: ChatRequest,
    request_id: str,
    correlation_id: str,
    start_time: float,
    db: AsyncSession,
    tenant_id: Optional[str] = None,
    api_key_id: Optional[str] = None,
    reservation=None,
    allowed=None,
    input_estimate: int = 0,
) -> StreamingResponse:
    """
    Handle streaming chat completion (Requirement 1.4).

    Returns SSE-formatted response using the provider's stream_completion().
    """
    async def event_generator():
        content_parts = []
        provider_used = "unknown"
        model_used = chat_request.model
        reported_usage = {}
        started = False
        cancelled = False
        unreported = []  # models that timed out and may still bill
        
        try:
            with tracer.start_as_current_span("provider_stream_invoke"):
                stream_obj, decision = await _routing_engine.stream_request(
                    chat_request, request_id=request_id, allowed=allowed
                )
                unreported = decision.timed_out
                provider_used = decision.provider
                model_used = decision.resolved_model
                
                async for chunk in stream_obj:
                    # The closing marker is sent once, below.
                    if chunk.strip() == "data: [DONE]":
                        continue
                    if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
                        try:
                            data = json.loads(chunk[6:].strip())
                            if "gateway_metadata" in data and "provider" in data["gateway_metadata"]:
                                provider_used = data["gateway_metadata"]["provider"]
                            if data.get("usage"):
                                reported_usage = data["usage"]
                                if not data.get("choices"):
                                    continue  # for cost tracking, not for the client
                            delta = data["choices"][0].get("delta", {}) if data.get("choices") else {}
                            if delta.get("content"):
                                content_parts.append(delta["content"])
                            for call in delta.get("tool_calls") or []:
                                function = call.get("function", {})
                                content_parts.append((function.get("name") or "") + (function.get("arguments") or ""))
                        except Exception:
                            pass
                    started = True
                    yield chunk
                yield "data: [DONE]\n\n"
        except Exception as exc:
            unreported = getattr(exc, "timed_out", unreported)
            logger.error("Streaming failed [%s]: %s", correlation_id, exc)
            err = build_error_response("provider_error", str(exc), correlation_id)
            yield f"data: {json.dumps(err.model_dump())}\n\n"
        except BaseException:
            cancelled = True
            raise
        finally:
            # A client that disconnects cancels this task. Shield the accounting,
            # or leaving early would skip the budget charge and the request log.
            with anyio.CancelScope(shield=True):
                # 1. Reconstruct full response & Count tokens
                final_content = "".join(content_parts)
                from app.services.token_counter import count_text_tokens
                # Use the provider's counts, and estimate only what it did not report.
                # A request that failed before any output costs nothing.
                prompt_tokens = reported_usage.get("prompt_tokens")
                if prompt_tokens is None:
                    prompt_tokens = count_request_tokens(chat_request) if started or cancelled else 0
                completion_tokens = reported_usage.get("completion_tokens")
                if completion_tokens is None:
                    completion_tokens = count_text_tokens(final_content, model_used) if final_content else 0
            
                # 2. Calculate cost
                cost_data = calculate_request_cost(model_used, {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens})
            
                # 3. Budget Tracking
                if reservation:
                    spent = Decimal(str(cost_data["cost_usd"]))
                    for model in unreported:
                        spent += cost_of(model, input_estimate, chat_request.max_tokens)
                    await _budget_manager.settle(reservation, spent)

                # 4. Record final metrics
                latency_ms = (time.time() - start_time) * 1000
                metrics.record_request(provider_used, latency_ms)
                metrics.record_cost(float(cost_data["cost_usd"]))
                metrics.record_tokens(prompt_tokens, completion_tokens)
            
                # 5. Log Request
                await request_logger.log_request_async(
                    db=db,
                    request_id=request_id,
                    model=model_used,
                    provider=provider_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    latency_ms=latency_ms,
                    cost_usd=Decimal(str(cost_data["cost_usd"])),
                    cache_status="MISS",
                    api_key_id=api_key_id,
                    tenant_id=tenant_id
                )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "X-Request-ID": request_id,
            "X-Correlation-ID": correlation_id,
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
