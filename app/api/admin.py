"""
Admin API endpoints.
Supports Requirements 2.5, 6.5, 6.6, 7.5.

Connected to real services: metrics, request logger, API key service.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Any, List, Optional

from fastapi import APIRouter, Query, Depends, HTTPException, Body
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select

from app.services.metrics import metrics
from app.services.request_logger import RequestLogger
from app.services.api_key_service import get_api_key_service
from app.api.dependencies import verify_admin_token
from app.db.database import get_db
from app.db.models import APIKey, RequestLog, Tenant

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin", 
    tags=["Admin"],
    dependencies=[Depends(verify_admin_token)]
)

# Only used for the S3 export; the entries themselves come from the database
_request_logger = RequestLogger()


def get_request_logger() -> RequestLogger:
    """Return the request logger instance (allows test injection)."""
    return _request_logger


@router.get("/api-keys")
async def list_api_keys(
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=1000),
) -> Dict[str, Any]:
    """List all API keys."""
    stmt = select(APIKey).limit(limit)
    result = await db.execute(stmt)
    keys = result.scalars().all()
    
    return {
        "keys": [
            {
                "id": str(k.id),
                "name": k.name,
                "prefix": k.key_prefix,
                "tenant_id": str(k.tenant_id),
                "is_active": k.is_active,
                "expires_at": k.expires_at.isoformat() if k.expires_at else None,
            }
            for k in keys
        ],
        "total": len(keys)
    }

@router.post("/api-keys")
async def create_api_key(
    tenant_id: str = Body(...),
    name: str = Body(...),
    rate_limit: int = Body(default=60),
    db: AsyncSession = Depends(get_db),
    service = Depends(get_api_key_service),
) -> Dict[str, Any]:
    """Create a new API key."""
    try:
        raw_key, key_obj = await service.create_key(
            db=db,
            tenant_id=uuid.UUID(tenant_id),
            name=name,
            rate_limit_per_minute=rate_limit,
        )
        return {
            "id": str(key_obj.id),
            "name": key_obj.name,
            "raw_key": raw_key,
            "prefix": key_obj.key_prefix,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/api-keys/{key_id}/rotate")
async def rotate_api_key(
    key_id: str,
    db: AsyncSession = Depends(get_db),
    service = Depends(get_api_key_service),
) -> Dict[str, Any]:
    """Rotate an API key."""
    try:
        raw_key, new_key = await service.rotate_key(
            db=db,
            key_id=uuid.UUID(key_id),
        )
        return {
            "new_id": str(new_key.id),
            "new_raw_key": raw_key,
            "old_id": key_id,
            "status": "rotated"
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.delete("/api-keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    db: AsyncSession = Depends(get_db),
    service = Depends(get_api_key_service),
) -> Dict[str, Any]:
    """Revoke (deactivate) an API key."""
    success = await service.deactivate_key(db, uuid.UUID(key_id))
    if not success:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"status": "success", "message": f"API key {key_id} deactivated"}


async def _recent_logs(db: AsyncSession, limit: int) -> List[Dict[str, Any]]:
    """The newest rows of the request log, shared by all workers."""
    rows = await db.execute(select(RequestLog).order_by(RequestLog.created_at.desc()).limit(limit))
    return [
        {
            "request_id": row.request_id,
            "created_at": row.created_at.isoformat(),
            "tenant_id": str(row.tenant_id) if row.tenant_id else None,
            "api_key_id": str(row.api_key_id) if row.api_key_id else None,
            "model": row.model,
            "provider": row.provider,
            "prompt_tokens": row.prompt_tokens,
            "completion_tokens": row.completion_tokens,
            "total_tokens": row.total_tokens,
            "latency_ms": row.latency_ms,
            "cost_usd": str(row.cost_usd),
        }
        for row in rows.scalars().all()
    ]


@router.get("/analytics")
async def get_analytics(
    hours: int = Query(default=24, ge=1, le=720),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Usage analytics (Requirement 7.5).

    Calls, tokens, cost and latency cover the billed provider calls of the last
    ``hours``, from the request log. Error and cache hit rates are not logged
    there, so they come from the worker that answers this request.
    """
    # The time window keeps this from reading the whole table
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = (await db.execute(
        select(
            RequestLog.provider,
            RequestLog.model,
            func.count(),
            func.sum(RequestLog.total_tokens),
            func.sum(RequestLog.cost_usd),
            func.sum(RequestLog.latency_ms),
        )
        .where(RequestLog.created_at >= since)
        .group_by(RequestLog.provider, RequestLog.model)
    )).all()

    providers: Dict[str, int] = {}
    models = []
    for provider, model, calls, tokens, cost, _ in rows:
        providers[provider] = providers.get(provider, 0) + calls
        models.append({"model": model, "requests": calls, "total_tokens": tokens, "cost_usd": str(cost)})
    calls = sum(row[2] for row in rows)
    m = metrics.get_metrics()

    return {
        "window_hours": hours,
        "total_requests": calls,
        "total_tokens": sum(row[3] for row in rows),
        "total_cost_usd": str(sum((row[4] for row in rows), Decimal("0"))),
        "avg_latency_ms": round(sum(row[5] for row in rows) / calls, 1) if calls else 0,
        "provider_breakdown": providers,
        "top_models": sorted(models, key=lambda item: item["requests"], reverse=True)[:10],
        "error_rate": m["gateway_error_rate"],
        "cache_hit_rate": m["cache_hit_rate"],
    }


@router.get("/logs")
async def get_logs(
    limit: int = Query(default=100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Queryable request logs (Requirement 6.5).
    Returns the newest entries first.
    """
    logs = await _recent_logs(db, limit)
    return {"logs": logs, "total": len(logs)}


@router.post("/logs/export")
async def export_logs(db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """
    Log export to S3 (Requirement 6.6). Exports the newest 10,000 entries.
    """
    return get_request_logger().export_logs_to_s3(await _recent_logs(db, 10_000))


@router.post("/config/reload")
async def reload_configuration() -> Dict[str, str]:
    """
    Reload configuration without service restart (Requirement 11.6).
    Clears the lru_cache on get_settings.
    """
    from app.core.config import get_settings
    get_settings.cache_clear()
    logger.info("Configuration hot-reloaded via admin endpoint.")
    return {"status": "success", "message": "Configuration reloaded"}


@router.put("/tenants/{tenant_id}/budget")
async def set_tenant_budget(
    tenant_id: uuid.UUID,
    monthly_cost_limit: Optional[float] = Body(None, embed=True, ge=0),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Set a tenant's monthly spending limit in USD. null restores the default."""
    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    tenant.monthly_cost_limit = monthly_cost_limit
    await db.commit()
    return {"tenant_id": str(tenant_id), "monthly_cost_limit": monthly_cost_limit}
