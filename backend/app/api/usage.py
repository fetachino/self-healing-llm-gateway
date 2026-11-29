"""Tenant-scoped usage attribution for features, classes, providers and models."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import RequestRecord, utcnow
from app.security import AuthContext, get_auth_context

router = APIRouter(prefix="/v1", tags=["usage"])


def _bucket() -> dict[str, Any]:
    return {"requests": 0, "tokens": 0, "cost_usd": 0.0, "cache_savings_usd": 0.0}


@router.get("/usage")
async def tenant_usage(
    window_minutes: int = Query(default=1440, ge=1, le=10080),
    feature: str | None = Query(default=None, max_length=80),
    request_class: str | None = Query(default=None, max_length=40),
    model: str | None = Query(default=None, max_length=120),
    status: str | None = Query(default=None, pattern="^(success|error)$"),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Return only the authenticated tenant's requests; provider names are outputs."""
    since = utcnow() - timedelta(minutes=window_minutes)
    query = select(RequestRecord).where(
        RequestRecord.tenant_id == auth.tenant_id,
        RequestRecord.started_at >= since,
        RequestRecord.source == "live",
    )
    if feature:
        query = query.where(RequestRecord.feature == feature)
    if request_class:
        query = query.where(RequestRecord.request_class == request_class.lower())
    if model:
        query = query.where(RequestRecord.public_model == model)
    if status:
        query = query.where(RequestRecord.status == status)
    rows = (await session.execute(query.order_by(RequestRecord.started_at.desc()))).scalars().all()
    by_feature: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_class: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_provider: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_model: dict[str, dict[str, Any]] = defaultdict(_bucket)
    totals = _bucket()
    for row in rows:
        cost = float(row.cost_usd or 0.0)
        bucket_values = {
            "requests": 1,
            "tokens": int(row.total_tokens or 0),
            "cost_usd": 0.0 if row.cache_hit else cost,
            "cache_savings_usd": cost if row.cache_hit else 0.0,
        }
        for bucket in (
            by_feature[row.feature or "default"],
            by_class[row.request_class or "default"],
            by_provider[row.provider or "none"],
            by_model[row.public_model or "unknown"],
            totals,
        ):
            for key, value in bucket_values.items():
                bucket[key] += value

    def rounded(data: dict[str, Any]) -> dict[str, Any]:
        return {field: round(value, 6) if field.endswith("_usd") else value for field, value in data.items()}

    def groups(values: dict[str, dict[str, Any]], key: str) -> list[dict[str, Any]]:
        return [
            {key: name, **rounded(data)}
            for name, data in sorted(values.items(), key=lambda item: item[1]["cost_usd"], reverse=True)
        ]

    return {
        "window_minutes": window_minutes,
        "filters": {
            "feature": feature,
            "request_class": request_class,
            "model": model,
            "status": status,
        },
        "totals": {
            **totals,
            "cost_usd": round(totals["cost_usd"], 6),
            "cache_savings_usd": round(totals["cache_savings_usd"], 6),
        },
        "by_feature": groups(by_feature, "feature"),
        "by_request_class": groups(by_class, "request_class"),
        "by_provider": groups(by_provider, "provider"),
        "by_model": groups(by_model, "model"),
        "recent": [
            {
                "id": row.id,
                "started_at": row.started_at.isoformat(),
                "feature": row.feature or "default",
                "request_class": row.request_class or "default",
                "provider": row.provider,
                "model": row.public_model,
                "status": row.status,
                "tokens": int(row.total_tokens or 0),
                "cost_usd": float(row.cost_usd or 0.0),
                "cache_hit": row.cache_hit,
                "routing_reason": row.routing_reason,
            }
            for row in rows[:20]
        ],
        "note": "Tenant-scoped attribution. Billable cost excludes cache hits; savings show avoided cost.",
    }
