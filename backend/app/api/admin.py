"""Read-only analytics and safe operator actions for the dashboard."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chaos import ChaosManager
from app.config import get_settings
from app.db import get_session
from app.errors import InvalidRequestError, NotFoundError
from app.logging_setup import redact
from app.metrics import BUDGET_REJECTED, render_metrics
from app.models import (
    ApiKey,
    AuditLog,
    BreakerTransition,
    BudgetHold,
    FeatureBudget,
    Provider,
    ProviderAttempt,
    QueueJob,
    RequestClass,
    RequestRecord,
    RoutingEvent,
    Tenant,
    utcnow,
)
from app.providers.base import Deployment
from app.providers.config import validate_deployment
from app.queue_service import get_worker, queue_depth
from app.redis_state import get_store
from app.routing.breaker import BreakerSnapshot, CircuitBreaker, policy_for
from app.routing.classes import (
    invalidate_class_cache,
    load_request_classes,
    parse_preferences,
)
from app.routing.engine import ADAPTERS
from app.routing.health import evaluate
from app.routing.registry import invalidate_provider_cache, load_deployments
from app.schemas import (
    ApiKeyCreate,
    FeatureBudgetUpdate,
    ProviderCreate,
    ProviderUpdate,
    RequestClassUpdate,
    TenantCreate,
    TenantUpdate,
)
from app.security import generate_api_key, require_admin

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])

MAX_WINDOW_MINUTES = 1440


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(ordered[int(position)])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (position - low))


def _combined_cost(row: RequestRecord) -> float:
    """Billable winner, failed retry attempts and hedge; cache has no charge."""
    if row.cache_hit:
        return 0.0
    return float(row.cost_usd or 0.0) + float(row.retry_cost_usd or 0.0) + float(row.hedge_cost_usd or 0.0)


def _combined_tokens(row: RequestRecord) -> int:
    return int(row.total_tokens or 0) + int(row.retry_total_tokens or 0) + int(row.hedge_total_tokens or 0)


async def _retry_attempts_by_request(
    session: AsyncSession, rows: Sequence[RequestRecord]
) -> dict[str, list[ProviderAttempt]]:
    """Return failed attempts that make up each row's retry charge.

    The request column can name one provider, but a request may retry across
    several. The attempt ledger is the authoritative per-provider attribution.
    """
    by_request = {row.id: row for row in rows if float(row.retry_cost_usd or 0.0) > 0}
    if not by_request:
        return {}
    attempts = (
        (
            await session.execute(
                select(ProviderAttempt).where(
                    ProviderAttempt.request_id.in_(list(by_request)),
                    ProviderAttempt.outcome == "error",
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[str, list[ProviderAttempt]] = defaultdict(list)
    for attempt in attempts:
        row = by_request.get(attempt.request_id)
        if row is None:
            continue
        # On a successful or cancelled request, a failed hedge leg is already
        # carried in hedge_cost_usd. On a fully failed request every failed
        # attempt is retry-billed.
        if row.status != "error" and attempt.is_hedge:
            continue
        grouped[attempt.request_id].append(attempt)
    return grouped


def _latency_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    return {
        "avg_ms": round(sum(values) / len(values), 2),
        "p50_ms": round(percentile(values, 0.50), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
        "p99_ms": round(percentile(values, 0.99), 2),
        "max_ms": round(max(values), 2),
    }


async def _audit(
    session: AsyncSession, action: str, target: str, detail: dict[str, Any] | None = None
) -> None:
    session.add(AuditLog(actor="admin", action=action, target=target, detail=detail or {}))
    await session.commit()


@router.get("/overview")
async def overview(
    window_minutes: int = Query(default=60, ge=1, le=MAX_WINDOW_MINUTES),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    since = utcnow() - timedelta(minutes=window_minutes)
    rows = (
        (
            await session.execute(
                select(RequestRecord)
                .where(RequestRecord.started_at >= since)
                .order_by(RequestRecord.started_at.desc())
                .limit(20000)
            )
        )
        .scalars()
        .all()
    )
    live = [row for row in rows if row.source == "live"]
    retry_attempts = await _retry_attempts_by_request(session, live)
    seed = [row for row in rows if row.source == "seed"]
    successes = [row for row in live if row.status == "success"]
    failures = [row for row in live if row.status == "error"]
    cache_hits = [row for row in live if row.cache_hit]
    billable = [row for row in live if not row.cache_hit]
    latencies = [float(row.latency_ms) for row in live if row.latency_ms is not None]
    total = len(live)
    providers: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"requests": 0, "errors": 0, "cost_usd": 0.0, "tokens": 0}
    )
    for row in live:
        key = row.provider or "none"
        providers[key]["requests"] += 1
        providers[key]["errors"] += 1 if row.status == "error" else 0
        if not row.cache_hit:
            providers[key]["cost_usd"] += float(row.cost_usd or 0.0)
            counted: set[str] = set()
            for attempt in retry_attempts.get(row.id, []):
                retry_key = attempt.provider
                if retry_key != key and retry_key not in counted:
                    providers[retry_key]["requests"] += 1
                    counted.add(retry_key)
                providers[retry_key]["cost_usd"] += float(attempt.cost_usd or 0.0)
                providers[retry_key]["tokens"] += int(attempt.total_tokens or 0)
        providers[key]["tokens"] += int(row.total_tokens or 0)
        if row.hedge_provider:
            # A hedge is a second upstream call. Attribute its cost and tokens to
            # the provider that served it, and count it as a provider call even
            # when that provider lost the race.
            hedge_key = row.hedge_provider
            if hedge_key != key:
                providers[hedge_key]["requests"] += 1
            if not row.cache_hit:
                providers[hedge_key]["cost_usd"] += float(row.hedge_cost_usd or 0.0)
            providers[hedge_key]["tokens"] += int(row.hedge_total_tokens or 0)
    for entry in providers.values():
        entry["cost_usd"] = round(entry["cost_usd"], 6)
    queue = await queue_depth(session)
    return {
        "window_minutes": window_minutes,
        "data_source": "live requests; seeded demo rows are reported separately",
        "totals": {
            "requests": total,
            "success": len(successes),
            "errors": len(failures),
            "in_flight_or_other": total - len(successes) - len(failures),
            "success_rate": round(len(successes) / total, 4) if total else 0.0,
            "cache_hits": len(cache_hits),
            "cache_hit_rate": round(len(cache_hits) / total, 4) if total else 0.0,
            "failovers": sum(int(row.failover_count or 0) for row in live),
            "retries": sum(int(row.retry_count or 0) for row in live),
            "tokens": sum(_combined_tokens(row) for row in live),
            "billable_requests": len(billable),
            "estimated_cost_usd": round(sum(_combined_cost(row) for row in billable), 6),
            "estimated_savings_usd": round(sum(float(row.cost_usd or 0.0) for row in cache_hits), 6),
        },
        "latency": _latency_stats(latencies),
        "providers": dict(providers),
        "queue": queue,
        "seed_rows": {
            "requests": len(seed),
            "note": "Synthetic demo history is illustrative only and excluded from live totals.",
        },
        "generated_at": utcnow().isoformat(),
    }


@router.get("/timeseries")
async def timeseries(
    window_minutes: int = Query(default=60, ge=5, le=MAX_WINDOW_MINUTES),
    bucket_seconds: int = Query(default=60, ge=10, le=3600),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    now = utcnow()
    since = now - timedelta(minutes=window_minutes)
    rows = (
        (
            await session.execute(
                select(RequestRecord)
                .where(RequestRecord.started_at >= since, RequestRecord.source == "live")
                .order_by(RequestRecord.started_at.asc())
                .limit(20000)
            )
        )
        .scalars()
        .all()
    )
    bucket_count = max(1, int(window_minutes * 60 / bucket_seconds))
    start_epoch = int(now.timestamp()) - bucket_count * bucket_seconds
    buckets: dict[int, dict[str, Any]] = {
        start_epoch + index * bucket_seconds: {
            "requests": 0,
            "errors": 0,
            "tokens": 0,
            "cost": 0.0,
            "latencies": [],
        }
        for index in range(bucket_count + 1)
    }
    for row in rows:
        moment = _aware(row.started_at)
        if moment is None:
            continue
        epoch = int(moment.timestamp())
        slot = start_epoch + ((epoch - start_epoch) // bucket_seconds) * bucket_seconds
        bucket = buckets.get(slot)
        if bucket is None:
            continue
        bucket["requests"] += 1
        bucket["errors"] += 1 if row.status == "error" else 0
        bucket["tokens"] += _combined_tokens(row)
        if not row.cache_hit:
            bucket["cost"] += _combined_cost(row)
        if row.latency_ms is not None:
            bucket["latencies"].append(float(row.latency_ms))
    series = []
    for slot in sorted(buckets):
        bucket = buckets[slot]
        series.append(
            {
                "timestamp": datetime.fromtimestamp(slot, tz=UTC).isoformat(),
                "requests": bucket["requests"],
                "errors": bucket["errors"],
                "tokens": bucket["tokens"],
                "cost_usd": round(bucket["cost"], 6),
                "p95_ms": round(percentile(bucket["latencies"], 0.95), 2),
            }
        )
    return {"bucket_seconds": bucket_seconds, "series": series}


def _start_of(period: str, now: datetime) -> datetime:
    if period == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def _scope_spend(
    session: AsyncSession,
    tenant_id: str,
    *,
    start: datetime,
    feature: str | None,
    scope: str,
    period: str,
    now: datetime,
) -> tuple[float, float]:
    spend_stmt = select(
        func.coalesce(
            func.sum(RequestRecord.cost_usd + RequestRecord.retry_cost_usd + RequestRecord.hedge_cost_usd),
            0.0,
        )
    ).where(
        RequestRecord.tenant_id == tenant_id,
        RequestRecord.started_at >= start,
        RequestRecord.cache_hit.is_(False),
    )
    if feature is not None:
        spend_stmt = spend_stmt.where(RequestRecord.feature == feature)
    spent = float((await session.execute(spend_stmt)).scalar_one() or 0.0)
    hold_stmt = select(func.coalesce(func.sum(BudgetHold.amount_usd), 0.0)).where(
        BudgetHold.tenant_id == tenant_id,
        BudgetHold.scope == scope,
        BudgetHold.period == period,
        BudgetHold.window_start == start,
        BudgetHold.expires_at > now,
    )
    if feature is not None:
        hold_stmt = hold_stmt.where(BudgetHold.feature == feature)
    reserved = float((await session.execute(hold_stmt)).scalar_one() or 0.0)
    return round(spent, 6), round(reserved, 6)


async def _budget_snapshot(session: AsyncSession, tenant: Tenant) -> dict[str, Any]:
    now = utcnow()
    result: dict[str, Any] = {}
    for period, field in (("day", "daily_budget_usd"), ("month", "monthly_budget_usd")):
        start = _start_of(period, now)
        spent, reserved = await _scope_spend(
            session,
            tenant.id,
            start=start,
            feature=None,
            scope="tenant",
            period=period,
            now=now,
        )
        result[period] = {
            "limit_usd": getattr(tenant, field),
            "spent_usd": spent,
            "reserved_usd": reserved,
            "available_usd": (
                None
                if getattr(tenant, field) is None
                else round(max(0.0, getattr(tenant, field) - spent - reserved), 6)
            ),
            "window_start": start.isoformat(),
        }
    return result


@router.get("/tenants")
async def tenants(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    rows = (await session.execute(select(Tenant).order_by(Tenant.name))).scalars().all()
    return {
        "tenants": [
            {
                "id": row.id,
                "name": row.name,
                "is_active": row.is_active,
                "rate_limit_rpm": row.rate_limit_rpm,
                "cache_enabled": row.cache_enabled,
                "budgets": await _budget_snapshot(session, row),
            }
            for row in rows
        ],
        "generated_at": utcnow().isoformat(),
    }


@router.patch("/tenants/{tenant_id}")
async def update_tenant(
    tenant_id: str,
    payload: TenantUpdate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise NotFoundError("Tenant not found")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise InvalidRequestError("No tenant fields supplied")
    if any(
        key in changes and changes[key] is None for key in ("is_active", "rate_limit_rpm", "cache_enabled")
    ):
        raise InvalidRequestError("is_active, rate_limit_rpm and cache_enabled cannot be null")
    for key, value in changes.items():
        setattr(tenant, key, value)
    tenant.updated_at = utcnow()
    await _audit(
        session,
        "tenant.update",
        tenant_id,
        {"fields": sorted(changes), "name": tenant.name},
    )
    return {
        "id": tenant.id,
        "name": tenant.name,
        "is_active": tenant.is_active,
        "rate_limit_rpm": tenant.rate_limit_rpm,
        "daily_budget_usd": tenant.daily_budget_usd,
        "monthly_budget_usd": tenant.monthly_budget_usd,
        "cache_enabled": tenant.cache_enabled,
        "budgets": await _budget_snapshot(session, tenant),
    }


@router.post("/tenants", status_code=201)
async def create_tenant(
    payload: TenantCreate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    settings = get_settings()
    existing = (await session.execute(select(Tenant).where(Tenant.name == payload.name))).scalar_one_or_none()
    if existing is not None:
        raise InvalidRequestError("A tenant with that name already exists")
    tenant = Tenant(
        name=payload.name,
        rate_limit_rpm=payload.rate_limit_rpm or settings.default_rate_limit_rpm,
        daily_budget_usd=payload.daily_budget_usd,
        monthly_budget_usd=payload.monthly_budget_usd,
        cache_enabled=payload.cache_enabled,
    )
    session.add(tenant)
    await session.flush()
    # Create the labelled counter children at zero before the first rejection.
    # Otherwise Prometheus first observes a brand-new series already at 1 and
    # `rate()`/`increase()` never see that first rejection as an increment.
    for scope in ("daily", "monthly"):
        BUDGET_REJECTED.labels(tenant=tenant.name, scope=scope)
    await _audit(
        session,
        "tenant.create",
        tenant.id,
        {
            "name": tenant.name,
            "rate_limit_rpm": tenant.rate_limit_rpm,
            "daily_budget_usd": tenant.daily_budget_usd,
            "monthly_budget_usd": tenant.monthly_budget_usd,
        },
    )
    return {
        "id": tenant.id,
        "name": tenant.name,
        "is_active": tenant.is_active,
        "rate_limit_rpm": tenant.rate_limit_rpm,
        "daily_budget_usd": tenant.daily_budget_usd,
        "monthly_budget_usd": tenant.monthly_budget_usd,
        "cache_enabled": tenant.cache_enabled,
        "budgets": await _budget_snapshot(session, tenant),
        "created_at": tenant.created_at.isoformat(),
    }


def _key_summary(key: ApiKey) -> dict[str, Any]:
    last_used = _aware(key.last_used_at)
    revoked = _aware(key.revoked_at)
    return {
        "id": key.id,
        "tenant_id": key.tenant_id,
        "name": key.name,
        "key_prefix": key.key_prefix,
        "created_at": key.created_at.isoformat(),
        "last_used_at": last_used.isoformat() if last_used else None,
        "revoked_at": revoked.isoformat() if revoked else None,
    }


@router.get("/tenants/{tenant_id}/keys")
async def tenant_keys(
    tenant_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found")
    keys = (
        (
            await session.execute(
                select(ApiKey).where(ApiKey.tenant_id == tenant_id).order_by(ApiKey.created_at)
            )
        )
        .scalars()
        .all()
    )
    return {
        "tenant_id": tenant_id,
        "keys": [_key_summary(key) for key in keys],
        "note": "Only the prefix is stored in readable form; the full key is shown once at creation.",
    }


@router.post("/tenants/{tenant_id}/keys", status_code=201)
async def create_tenant_key(
    tenant_id: str,
    payload: ApiKeyCreate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found")
    plaintext = prefix = key_hash = ""
    for _ in range(5):
        plaintext, prefix, key_hash = generate_api_key()
        collision = (
            await session.execute(select(ApiKey.id).where(ApiKey.key_prefix == prefix))
        ).scalar_one_or_none()
        if collision is None:
            break
    else:
        raise InvalidRequestError("Unable to allocate a unique API key prefix")
    key = ApiKey(tenant_id=tenant_id, name=payload.name, key_prefix=prefix, key_hash=key_hash)
    session.add(key)
    await session.flush()
    await _audit(
        session,
        "api_key.create",
        key.id,
        {"tenant_id": tenant_id, "tenant": tenant.name, "name": key.name, "key_prefix": prefix},
    )
    return {
        **_key_summary(key),
        "api_key": plaintext,
        "note": "Store this key now. The gateway never returns the plaintext again.",
    }


@router.delete("/tenants/{tenant_id}/keys/{key_id}")
async def revoke_tenant_key(
    tenant_id: str,
    key_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    key = (
        await session.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id))
    ).scalar_one_or_none()
    if key is None:
        raise NotFoundError("API key not found")
    if key.revoked_at is None:
        key.revoked_at = utcnow()
        await _audit(
            session,
            "api_key.revoke",
            key.id,
            {"tenant_id": tenant_id, "name": key.name, "key_prefix": key.key_prefix},
        )
    return _key_summary(key)


@router.get("/tenants/{tenant_id}/budgets")
async def tenant_budgets(
    tenant_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise NotFoundError("Tenant not found")
    now = utcnow()
    features = []
    feature_rows = (
        (
            await session.execute(
                select(FeatureBudget)
                .where(FeatureBudget.tenant_id == tenant_id)
                .order_by(FeatureBudget.feature)
            )
        )
        .scalars()
        .all()
    )
    for row in feature_rows:
        periods: dict[str, Any] = {}
        for period, field in (("day", "daily_budget_usd"), ("month", "monthly_budget_usd")):
            start = _start_of(period, now)
            spent, reserved = await _scope_spend(
                session,
                tenant_id,
                start=start,
                feature=row.feature,
                scope="feature",
                period=period,
                now=now,
            )
            periods[period] = {
                "limit_usd": getattr(row, field),
                "spent_usd": spent,
                "reserved_usd": reserved,
                "available_usd": (
                    None
                    if getattr(row, field) is None
                    else round(max(0.0, getattr(row, field) - spent - reserved), 6)
                ),
                "window_start": start.isoformat(),
            }
        features.append({"feature": row.feature, "budgets": periods})
    return {
        "tenant_id": tenant.id,
        "tenant": tenant.name,
        "budgets": await _budget_snapshot(session, tenant),
        "features": features,
        "generated_at": now.isoformat(),
    }


@router.put("/tenants/{tenant_id}/features/{feature}")
async def set_feature_budget(
    tenant_id: str,
    feature: str,
    payload: FeatureBudgetUpdate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise NotFoundError("Tenant not found")
    if not feature or len(feature) > 80:
        raise InvalidRequestError("Feature name must be between 1 and 80 characters")
    row = (
        await session.execute(
            select(FeatureBudget).where(
                FeatureBudget.tenant_id == tenant_id,
                FeatureBudget.feature == feature,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = FeatureBudget(tenant_id=tenant_id, feature=feature)
        session.add(row)
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise InvalidRequestError("No feature budget fields supplied")
    for key, value in changes.items():
        setattr(row, key, value)
    row.updated_at = utcnow()
    await _audit(
        session,
        "feature_budget.upsert",
        f"{tenant_id}:{feature}",
        {"fields": sorted(changes)},
    )
    return await tenant_budgets(tenant_id, session)


@router.delete("/tenants/{tenant_id}/features/{feature}")
async def delete_feature_budget(
    tenant_id: str,
    feature: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            select(FeatureBudget).where(
                FeatureBudget.tenant_id == tenant_id,
                FeatureBudget.feature == feature,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Feature budget not found")
    await session.delete(row)
    await _audit(session, "feature_budget.delete", f"{tenant_id}:{feature}", {})
    return {"deleted": True, "tenant_id": tenant_id, "feature": feature}


@router.get("/attempts")
async def attempts(
    window_minutes: int = Query(default=60, ge=1, le=MAX_WINDOW_MINUTES),
    tenant_id: str | None = Query(default=None),
    feature: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    outcome: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    since = utcnow() - timedelta(minutes=window_minutes)
    stmt = select(ProviderAttempt).where(ProviderAttempt.created_at >= since)
    if tenant_id:
        stmt = stmt.where(ProviderAttempt.tenant_id == tenant_id)
    if feature:
        stmt = stmt.where(ProviderAttempt.feature == feature)
    if provider:
        stmt = stmt.where(ProviderAttempt.provider == provider)
    if outcome:
        stmt = stmt.where(ProviderAttempt.outcome == outcome)
    rows = (
        (await session.execute(stmt.order_by(ProviderAttempt.created_at.desc()).limit(limit))).scalars().all()
    )
    return {
        "window_minutes": window_minutes,
        "attempts": [
            {
                "id": row.id,
                "request_id": row.request_id,
                "tenant_id": row.tenant_id,
                "feature": row.feature,
                "request_class": row.request_class,
                "provider": row.provider,
                "model": row.model,
                "attempt": row.attempt_number,
                "is_hedge": row.is_hedge,
                "outcome": row.outcome,
                "error_class": row.error_class,
                "latency_ms": row.latency_ms,
                "tokens": {
                    "input": row.input_tokens,
                    "output": row.output_tokens,
                    "cached_input": row.cached_input_tokens,
                    "total": row.total_tokens,
                    "estimated": row.usage_estimated,
                },
                "cost": {
                    "usd": row.cost_usd,
                    "source": row.cost_source,
                    "pricing_version": row.pricing_version,
                    "provider_reported_usd": row.provider_reported_cost_usd,
                    "gateway_estimated_usd": row.gateway_estimated_cost_usd,
                },
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ],
        "generated_at": utcnow().isoformat(),
    }


@router.get("/providers")
async def providers(
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    deployments = await load_deployments(session, force=True)
    names = [item.name for item in deployments]
    store = get_store()
    policies = {deployment.name: policy_for(deployment) for deployment in deployments}
    health = await store.health_snapshots(
        names, windows={deployment.name: deployment.health_window_seconds for deployment in deployments}
    )
    breakers = await CircuitBreaker(store).snapshots(names, policies=policies)
    since = utcnow() - timedelta(hours=1)
    attempt_rows = (
        await session.execute(
            select(
                RoutingEvent.provider,
                RoutingEvent.outcome,
                func.count(),
                func.avg(RoutingEvent.latency_ms),
            )
            .where(RoutingEvent.created_at >= since)
            .group_by(RoutingEvent.provider, RoutingEvent.outcome)
        )
    ).all()
    attempt_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"attempts": 0, "successes": 0, "failures": 0, "avg_latency_ms": 0.0}
    )
    for provider, outcome, count, avg_latency in attempt_rows:
        stats = attempt_stats[provider]
        stats["attempts"] += int(count)
        if outcome == "success":
            stats["successes"] += int(count)
        elif outcome == "error":
            stats["failures"] += int(count)
        if avg_latency is not None:
            stats["avg_latency_ms"] = round(float(avg_latency), 2)
    data = []
    for deployment in deployments:
        snapshot = health.get(deployment.name, {})
        breaker = breakers.get(
            deployment.name,
            BreakerSnapshot(deployment.name, "closed", 0, 0, 0, 0, 0),
        )
        evaluated = evaluate(deployment.name, snapshot, breaker)
        status = evaluated.status
        data.append(
            {
                **deployment.to_public_dict(),
                "health": {**evaluated.to_dict(), "status": status, "raw": snapshot},
                "breaker": breaker.to_dict(),
                "recent": attempt_stats.get(
                    deployment.name, {"attempts": 0, "successes": 0, "failures": 0, "avg_latency_ms": 0.0}
                ),
                "adapter_ready": deployment.kind in ADAPTERS,
            }
        )
    return {"providers": data, "generated_at": utcnow().isoformat()}


@router.get("/providers/{provider_name}/validate")
async def validate_provider(
    provider_name: str, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    row = (await session.execute(select(Provider).where(Provider.name == provider_name))).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Provider {provider_name!r} does not exist")
    report = validate_deployment(Deployment.from_row(row))
    report["enabled"] = bool(row.enabled)
    return report


@router.delete("/request-classes/{name}")
async def delete_request_class(name: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    class_name = name.strip().lower()
    row = await session.get(RequestClass, class_name)
    if row is None:
        raise NotFoundError(f"Request class {class_name!r} does not exist")
    await session.delete(row)
    await session.commit()
    invalidate_class_cache()
    await _audit(session, "request_class.delete", class_name)
    return {"deleted": True, "name": class_name}


@router.post("/providers", status_code=201)
async def create_provider(
    payload: ProviderCreate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Register a deployment without requiring demo seeding.

    Credentials never cross this API: api_key_env names the environment
    variable the process reads, and the response only reports that name.
    """
    name = payload.name.strip()
    if not name or not all(character.isalnum() or character in "._:-" for character in name):
        raise InvalidRequestError("Provider names accept letters, digits, dot, underscore, colon and hyphen")
    if payload.kind == "litellm" and not payload.api_key_env:
        raise InvalidRequestError("api_key_env is required for litellm providers")
    existing = (await session.execute(select(Provider).where(Provider.name == name))).scalar_one_or_none()
    if existing is not None:
        raise InvalidRequestError(f"Provider {name!r} already exists", code="provider_exists")
    row = Provider(**payload.model_dump() | {"name": name})
    session.add(row)
    await session.commit()
    await session.refresh(row)
    invalidate_provider_cache()
    await _audit(session, "provider.create", name, {"kind": row.kind, "enabled": row.enabled})
    provider = Deployment.from_row(row).to_public_dict()
    provider["enabled"] = bool(row.enabled)
    return {"provider": provider}


@router.patch("/providers/{provider_name}")
async def update_provider(
    provider_name: str,
    payload: ProviderUpdate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Operational toggle used by the opt-in live smoke test and operators.

    Secrets are never accepted here: ``api_key_env`` names an environment
    variable that the process reads when it constructs the provider.
    """
    row = (await session.execute(select(Provider).where(Provider.name == provider_name))).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Provider {provider_name!r} does not exist")
    changes = payload.model_dump(exclude_none=True)
    if not changes:
        raise InvalidRequestError("No provider fields were supplied")
    for key, value in changes.items():
        setattr(row, key, value)
    await session.commit()
    invalidate_provider_cache()
    await _audit(session, "provider.update", provider_name, changes)
    provider = Deployment.from_row(row).to_public_dict()
    provider["enabled"] = bool(row.enabled)
    return {"provider": provider, "updated": sorted(changes)}


@router.get("/request-classes")
async def request_classes(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    rows = (await session.execute(select(RequestClass).order_by(RequestClass.name))).scalars().all()
    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "name": row.name,
            "description": row.description,
            "enabled": row.enabled,
            "preferences": row.preferences,
            "max_attempts": row.max_attempts,
            "hedge_enabled": row.hedge_enabled,
            "hedge_delay_ms": row.hedge_delay_ms,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        try:
            parse_preferences(row.preferences)
            item["valid"] = True
        except ValueError as exc:
            item["valid"] = False
            item["validation_error"] = str(exc)
        items.append(item)
    return {"classes": items, "routing_classes": sorted(await load_request_classes(session, force=True))}


@router.put("/request-classes/{name}")
async def update_request_class(
    name: str,
    payload: RequestClassUpdate,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    class_name = name.strip().lower()
    if (
        not class_name
        or len(class_name) > 40
        or not all(character.isalnum() or character in "._:-" for character in class_name)
    ):
        raise InvalidRequestError(
            "Request class names accept 1-40 letters, digits, dot, underscore, colon and hyphen"
        )
    try:
        parse_preferences([item.model_dump(exclude_none=True) for item in payload.preferences])
    except ValueError as exc:
        raise InvalidRequestError(str(exc), code="invalid_request_class") from exc
    deployments = await load_deployments(session)
    known = {item.name for item in deployments}
    missing = [item.provider for item in payload.preferences if item.provider not in known]
    if missing:
        raise InvalidRequestError(f"Unknown provider(s): {', '.join(missing)}", code="invalid_request_class")
    row = (
        await session.execute(select(RequestClass).where(RequestClass.name == class_name))
    ).scalar_one_or_none()
    if row is None:
        row = RequestClass(name=class_name)
        session.add(row)
    row.description = payload.description
    row.preferences = [item.model_dump(exclude_none=True) for item in payload.preferences]
    row.max_attempts = payload.max_attempts
    row.enabled = payload.enabled
    row.hedge_enabled = payload.hedge_enabled
    row.hedge_delay_ms = payload.hedge_delay_ms
    await session.commit()
    invalidate_provider_cache()
    invalidate_class_cache()
    await _audit(session, "request_class.update", class_name)
    return {
        "name": row.name,
        "description": row.description,
        "enabled": row.enabled,
        "preferences": row.preferences,
        "max_attempts": row.max_attempts,
        "hedge_enabled": row.hedge_enabled,
        "hedge_delay_ms": row.hedge_delay_ms,
    }


@router.get("/breakers")
async def breakers(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    deployments = await load_deployments(session, force=True)
    names = [item.name for item in deployments]
    policies = {item.name: policy_for(item) for item in deployments}
    snapshots = await CircuitBreaker(get_store()).snapshots(names, policies=policies)
    health = await get_store().health_snapshots(
        names, windows={item.name: item.health_window_seconds for item in deployments}
    )
    transitions = (
        (
            await session.execute(
                select(BreakerTransition).order_by(BreakerTransition.created_at.desc()).limit(25)
            )
        )
        .scalars()
        .all()
    )
    return {
        "breakers": {
            name: {**snapshot.to_dict(), "health": health.get(name, {})}
            for name, snapshot in snapshots.items()
        },
        "transitions": [
            {
                "provider": row.provider,
                "from": row.from_state,
                "to": row.to_state,
                "reason": row.reason,
                "request_id": row.request_id,
                "created_at": row.created_at.isoformat(),
            }
            for row in transitions
        ],
    }


@router.post("/providers/{provider_name}/health/reset")
async def reset_health(provider_name: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    exists = (
        await session.execute(select(Provider).where(Provider.name == provider_name))
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"Provider {provider_name!r} does not exist")
    store = get_store()
    await store.clear_health(provider_name)
    await CircuitBreaker(store).reset(provider_name)
    await _audit(session, "health.reset", provider_name)
    return {"provider": provider_name, "health": "cleared", "state": "closed"}


@router.post("/breakers/{provider_name}/reset")
async def reset_breaker(provider_name: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    exists = (
        await session.execute(select(Provider).where(Provider.name == provider_name))
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"Provider {provider_name!r} does not exist")
    await CircuitBreaker(get_store()).reset(provider_name)
    await _audit(session, "breaker.reset", provider_name)
    return {"provider": provider_name, "state": "closed"}


@router.get("/requests")
async def requests_list(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    tenant_id: str | None = Query(default=None),
    feature: str | None = Query(default=None),
    request_class: str | None = Query(default=None),
    source: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(RequestRecord)
    if status:
        stmt = stmt.where(RequestRecord.status == status)
    if provider:
        stmt = stmt.where(RequestRecord.provider == provider)
    if tenant_id:
        stmt = stmt.where(RequestRecord.tenant_id == tenant_id)
    if feature:
        stmt = stmt.where(RequestRecord.feature == feature)
    if request_class:
        stmt = stmt.where(RequestRecord.request_class == request_class.lower())
    if source:
        stmt = stmt.where(RequestRecord.source == source)
    if search:
        stmt = stmt.where(RequestRecord.id.startswith(search))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (
        (await session.execute(stmt.order_by(RequestRecord.started_at.desc()).offset(offset).limit(limit)))
        .scalars()
        .all()
    )
    return {
        "total": int(total),
        "items": [
            {
                "id": row.id,
                "status": row.status,
                "provider": row.provider,
                "tenant_id": row.tenant_id,
                "feature": row.feature or "default",
                "request_class": row.request_class or "default",
                "routing_reason": row.routing_reason,
                "public_model": row.public_model,
                "model": row.model,
                "started_at": row.started_at.isoformat(),
                "latency_ms": row.latency_ms,
                "total_tokens": row.total_tokens,
                "cost_usd": round(float(row.cost_usd or 0.0), 6),
                "billable_cost_usd": round(_combined_cost(row), 8),
                "billable_tokens": 0 if row.cache_hit else _combined_tokens(row),
                "retry_cost_usd": round(float(row.retry_cost_usd or 0.0), 8),
                "pricing_version": row.pricing_version,
                "cost_source": row.cost_source,
                "routing_outcome": row.routing_outcome,
                "cache_hit": row.cache_hit,
                "streamed": row.streamed,
                "deferred": row.deferred,
                "failover_count": row.failover_count,
                "retry_count": row.retry_count,
                "error_class": row.error_class,
                "source": row.source,
            }
            for row in rows
        ],
    }


@router.get("/requests/{request_id}")
async def request_detail(request_id: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    row = await session.get(RequestRecord, request_id)
    if row is None:
        raise NotFoundError("Request not found")
    events = (
        (
            await session.execute(
                select(RoutingEvent).where(RoutingEvent.request_id == request_id).order_by(RoutingEvent.seq)
            )
        )
        .scalars()
        .all()
    )
    attempts = (
        (
            await session.execute(
                select(ProviderAttempt)
                .where(ProviderAttempt.request_id == request_id)
                .order_by(ProviderAttempt.attempt_number, ProviderAttempt.id)
            )
        )
        .scalars()
        .all()
    )
    retry_providers = sorted(
        {
            attempt.provider
            for attempt in attempts
            if attempt.outcome == "error" and (row.status == "error" or not attempt.is_hedge)
        }
    )
    return {
        "request": {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "api_key_id": row.api_key_id,
            "status": row.status,
            "provider": row.provider,
            "feature": row.feature or "default",
            "request_class": row.request_class or "default",
            "routing_reason": row.routing_reason,
            "public_model": row.public_model,
            "model": row.model,
            "started_at": row.started_at.isoformat(),
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            "latency_ms": row.latency_ms,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "total_tokens": row.total_tokens,
            "usage_estimated": row.usage_estimated,
            "cost_usd": row.cost_usd,
            "cost_source": row.cost_source,
            "pricing_version": row.pricing_version,
            "cached_input_tokens": row.cached_input_tokens,
            "retry_cost_usd": row.retry_cost_usd,
            "retry_provider": row.retry_provider,
            "retry_input_tokens": row.retry_input_tokens,
            "retry_output_tokens": row.retry_output_tokens,
            "retry_total_tokens": row.retry_total_tokens,
            "budget_reserved_usd": row.budget_reserved_usd,
            "billable_cost_usd": round(_combined_cost(row), 8),
            "billable_tokens": 0 if row.cache_hit else _combined_tokens(row),
            "hedge_provider": row.hedge_provider,
            "hedge_outcome": row.hedge_outcome,
            "hedge_latency_ms": row.hedge_latency_ms,
            "hedge_cost_usd": row.hedge_cost_usd,
            "hedge_input_tokens": row.hedge_input_tokens,
            "hedge_output_tokens": row.hedge_output_tokens,
            "hedge_total_tokens": row.hedge_total_tokens,
            "hedge_cost_source": row.hedge_cost_source,
            "routing_outcome": row.routing_outcome,
            "retry_count": row.retry_count,
            "failover_count": row.failover_count,
            "cache_hit": row.cache_hit,
            "streamed": row.streamed,
            "deferred": row.deferred,
            "source": row.source,
            "error_class": row.error_class,
            "error_message": row.error_message,
            "request_preview": redact(row.request_preview or ""),
            "response_preview": redact(row.response_preview or ""),
            "request_hash": row.request_hash,
            "retry": {
                "provider": row.retry_provider,
                "providers": retry_providers,
                "cost_usd": round(float(row.retry_cost_usd or 0.0), 8),
                "tokens": int(row.retry_total_tokens or 0),
            }
            if row.retry_cost_usd or row.retry_provider or retry_providers
            else None,
            "attempt_ledger": [
                {
                    "id": attempt.id,
                    "attempt": attempt.attempt_number,
                    "provider": attempt.provider,
                    "model": attempt.model,
                    "outcome": attempt.outcome,
                    "is_hedge": attempt.is_hedge,
                    "error_class": attempt.error_class,
                    "latency_ms": attempt.latency_ms,
                    "tokens": {
                        "input": attempt.input_tokens,
                        "output": attempt.output_tokens,
                        "cached_input": attempt.cached_input_tokens,
                        "total": attempt.total_tokens,
                        "estimated": attempt.usage_estimated,
                    },
                    "cost": {
                        "usd": attempt.cost_usd,
                        "source": attempt.cost_source,
                        "pricing_version": attempt.pricing_version,
                        "provider_reported_usd": attempt.provider_reported_cost_usd,
                        "gateway_estimated_usd": attempt.gateway_estimated_cost_usd,
                    },
                }
                for attempt in attempts
            ],
        },
        "events": [
            {
                "seq": event.seq,
                "attempt": event.attempt,
                "provider": event.provider,
                "outcome": event.outcome,
                "error_class": event.error_class,
                "latency_ms": event.latency_ms,
                "chaos": event.chaos,
                "is_hedge": event.is_hedge,
                "detail": event.detail,
                "created_at": event.created_at.isoformat(),
            }
            for event in events
        ],
    }


@router.get("/queue")
async def queue_view(
    state: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(QueueJob)
    if state:
        stmt = stmt.where(QueueJob.state == state)
    rows = (await session.execute(stmt.order_by(QueueJob.created_at.desc()).limit(limit))).scalars().all()
    return {
        "depth": await queue_depth(session),
        "worker_running": get_worker().running,
        "items": [
            {
                "id": row.id,
                "state": row.state,
                "attempts": row.attempts,
                "max_attempts": row.max_attempts,
                "created_at": row.created_at.isoformat(),
                "next_attempt_at": row.next_attempt_at.isoformat(),
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                "last_error": row.last_error,
                "request_id": row.request_id,
                "idempotency_key": row.idempotency_key,
            }
            for row in rows
        ],
    }


@router.post("/queue/{job_id}/retry")
async def retry_job(job_id: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    job = await session.get(QueueJob, job_id)
    if job is None:
        raise NotFoundError("Queue job not found")
    if job.state not in ("dead", "cancelled"):
        raise InvalidRequestError("Only dead or cancelled jobs can be retried manually")
    job.state = "pending"
    job.attempts = 0
    job.last_error = None
    job.next_attempt_at = utcnow()
    job.completed_at = None
    await session.commit()
    await _audit(session, "queue.retry", job_id)
    with suppress(Exception):
        await get_store().notify_queue()
    return {"id": job_id, "state": "pending"}


@router.get("/costs")
async def costs(
    window_minutes: int = Query(default=1440, ge=1, le=10080),
    tenant_id: str | None = Query(default=None),
    feature: str | None = Query(default=None),
    request_class: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    model: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    since = utcnow() - timedelta(minutes=window_minutes)
    stmt = select(RequestRecord).where(RequestRecord.started_at >= since, RequestRecord.source == "live")
    if tenant_id:
        stmt = stmt.where(RequestRecord.tenant_id == tenant_id)
    if feature:
        stmt = stmt.where(RequestRecord.feature == feature)
    if request_class:
        stmt = stmt.where(RequestRecord.request_class == request_class.lower())
    if provider:
        stmt = stmt.where(RequestRecord.provider == provider)
    if model:
        stmt = stmt.where(RequestRecord.public_model == model)
    rows = (await session.execute(stmt.order_by(RequestRecord.started_at.desc()))).scalars().all()
    retry_attempts = await _retry_attempts_by_request(session, rows)
    tenant_names = {row.id: row.name for row in (await session.execute(select(Tenant.id, Tenant.name))).all()}

    def bucket() -> dict[str, Any]:
        return {"requests": 0, "cost_usd": 0.0, "tokens": 0, "cache_savings_usd": 0.0, "errors": 0}

    by_provider: dict[str, dict[str, Any]] = defaultdict(bucket)
    by_model: dict[str, dict[str, Any]] = defaultdict(bucket)
    by_tenant: dict[str, dict[str, Any]] = defaultdict(bucket)
    by_feature: dict[str, dict[str, Any]] = defaultdict(bucket)
    by_class: dict[str, dict[str, Any]] = defaultdict(bucket)
    by_source: dict[str, float] = defaultdict(float)
    for row in rows:
        cost = float(row.cost_usd or 0.0)
        hedge_cost = float(row.hedge_cost_usd or 0.0)
        retry_cost = float(row.retry_cost_usd or 0.0)
        hedge_tokens = int(row.hedge_total_tokens or 0)
        retry_tokens = int(row.retry_total_tokens or 0)
        values = {
            "requests": 1,
            "tokens": int(row.total_tokens or 0) + hedge_tokens + retry_tokens,
            "cost_usd": 0.0 if row.cache_hit else cost + hedge_cost + retry_cost,
            "cache_savings_usd": cost if row.cache_hit else 0.0,
            "errors": 1 if row.status == "error" else 0,
        }
        for target in (
            by_model[row.public_model or "unknown"],
            by_tenant[tenant_names.get(row.tenant_id, row.tenant_id)],
            by_feature[row.feature or "default"],
            by_class[row.request_class or "default"],
        ):
            for key, value in values.items():
                target[key] += value
        provider_name = row.provider or "none"
        provider_values = {
            "requests": 1,
            "tokens": int(row.total_tokens or 0),
            "cost_usd": 0.0 if row.cache_hit else cost,
            "cache_savings_usd": cost if row.cache_hit else 0.0,
            "errors": 1 if row.status == "error" else 0,
        }
        for key, value in provider_values.items():
            by_provider[provider_name][key] += value
        if row.hedge_provider:
            hedge_provider = row.hedge_provider
            if hedge_provider != provider_name:
                by_provider[hedge_provider]["requests"] += 1
            by_provider[hedge_provider]["tokens"] += hedge_tokens
            if not row.cache_hit:
                by_provider[hedge_provider]["cost_usd"] += hedge_cost
        if not row.cache_hit:
            counted: set[str] = set()
            for attempt in retry_attempts.get(row.id, []):
                retry_provider = attempt.provider
                if retry_provider != provider_name and retry_provider not in counted:
                    by_provider[retry_provider]["requests"] += 1
                    counted.add(retry_provider)
                by_provider[retry_provider]["tokens"] += int(attempt.total_tokens or 0)
                by_provider[retry_provider]["cost_usd"] += float(attempt.cost_usd or 0.0)
        if not row.cache_hit:
            by_source[row.cost_source] += cost
            if hedge_cost:
                by_source[row.hedge_cost_source or "unavailable"] += hedge_cost
            if retry_cost:
                by_source["gateway_estimate"] += retry_cost
    billable = [row for row in rows if not row.cache_hit]

    def grouped(data: dict[str, dict[str, Any]], key: str) -> list[dict[str, Any]]:
        return [
            {
                key: name,
                **{
                    field: round(value, 6) if field.endswith("_usd") else value
                    for field, value in values.items()
                },
            }
            for name, values in sorted(data.items(), key=lambda item: item[1]["cost_usd"], reverse=True)
        ]

    return {
        "window_minutes": window_minutes,
        "tenants": [
            {"id": key, "name": value}
            for key, value in sorted(tenant_names.items(), key=lambda item: item[1])
        ],
        "filters": {
            "tenant_id": tenant_id,
            "feature": feature,
            "request_class": request_class,
            "provider": provider,
            "model": model,
        },
        "totals": {
            "requests": len(rows),
            "billable_requests": len(billable),
            "estimated_cost_usd": round(sum(_combined_cost(row) for row in billable), 6),
            "tokens": sum(_combined_tokens(row) for row in rows),
            "cache_savings_usd": round(sum(float(row.cost_usd or 0.0) for row in rows if row.cache_hit), 6),
            "provider_reported_usd": round(by_source.get("provider_reported", 0.0), 6),
            "gateway_estimated_usd": round(by_source.get("gateway_estimate", 0.0), 6),
            "unavailable_pricing_usd": round(by_source.get("unavailable", 0.0), 6),
        },
        "by_provider": grouped(by_provider, "provider"),
        "by_model": grouped(by_model, "model"),
        "by_tenant": grouped(by_tenant, "tenant"),
        "by_feature": grouped(by_feature, "feature"),
        "by_request_class": grouped(by_class, "request_class"),
        "note": (
            "Billable cost excludes cache hits and includes any billable hedge call; "
            "cache_savings_usd is the avoided cost. Costs are gateway estimates unless "
            "cost_source is provider_reported. Not billing data."
        ),
    }


@router.get("/errors")
async def errors(
    window_minutes: int = Query(default=1440, ge=1, le=10080),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    since = utcnow() - timedelta(minutes=window_minutes)
    grouped = (
        await session.execute(
            select(RequestRecord.error_class, RequestRecord.provider, func.count())
            .where(
                RequestRecord.started_at >= since,
                RequestRecord.status == "error",
                RequestRecord.source == "live",
            )
            .group_by(RequestRecord.error_class, RequestRecord.provider)
        )
    ).all()
    recent = (
        (
            await session.execute(
                select(RequestRecord)
                .where(RequestRecord.status == "error", RequestRecord.source == "live")
                .order_by(RequestRecord.started_at.desc())
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    return {
        "groups": [
            {"error_class": row[0] or "unknown", "provider": row[1] or "none", "count": int(row[2])}
            for row in grouped
        ],
        "recent": [
            {
                "id": row.id,
                "provider": row.provider,
                "public_model": row.public_model,
                "error_class": row.error_class,
                "error_message": redact(row.error_message or ""),
                "started_at": row.started_at.isoformat(),
                "latency_ms": row.latency_ms,
                "retry_count": row.retry_count,
                "failover_count": row.failover_count,
            }
            for row in recent
        ],
    }


@router.get("/chaos")
async def chaos_state(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    specs = await ChaosManager(get_store()).active()
    return {
        "enabled": get_settings().chaos_enabled,
        "active": specs,
        "note": "Chaos endpoints require the separate X-Chaos-Key credential.",
    }


@router.get("/config")
async def config_view(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    settings = get_settings()
    deployments = await load_deployments(session, force=True)
    models = sorted({item.public_model for item in deployments})
    return {
        "app": {
            "name": settings.app_name,
            "version": settings.version,
            "environment": settings.environment,
            "default_public_model": settings.default_public_model,
            "database": "postgresql" if settings.database_url.startswith("postgresql") else "sqlite",
            "redis_configured": bool(settings.redis_url),
        },
        "routing": {
            "max_attempts_per_request": settings.max_attempts_per_request,
            "retry_base_delay_seconds": settings.retry_base_delay_seconds,
            "retry_max_delay_seconds": settings.retry_max_delay_seconds,
            "request_timeout_seconds": settings.request_timeout_seconds,
        },
        "breaker": {
            "failure_threshold": settings.breaker_failure_threshold,
            "window_seconds": settings.breaker_window_seconds,
            "cooldown_seconds": settings.breaker_cooldown_seconds,
            "max_cooldown_seconds": settings.breaker_max_cooldown_seconds,
            "cooldown_multiplier": settings.breaker_cooldown_multiplier,
            "half_open_probes": settings.breaker_half_open_probes,
        },
        "cache": {
            "enabled": settings.cache_enabled,
            "ttl_seconds": settings.cache_ttl_seconds,
            "max_payload_bytes": settings.cache_max_payload_bytes,
        },
        "queue": {
            "enabled": settings.queue_enabled,
            "max_depth": settings.queue_max_depth,
            "max_attempts": settings.queue_max_attempts,
            "poll_interval_seconds": settings.queue_poll_interval_seconds,
            "worker_concurrency": settings.queue_worker_concurrency,
        },
        "features": {
            "chaos_enabled": settings.chaos_enabled,
            "otel_enabled": settings.otel_enabled,
            "langfuse_enabled": settings.langfuse_enabled,
            "streaming": True,
            "deferred_queue": settings.queue_enabled,
        },
        "models": models,
        "providers": [item.to_public_dict() for item in deployments],
    }


@router.get("/audit")
async def audit_log(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    rows = (
        (await session.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(50)))
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": row.id,
                "actor": row.actor,
                "action": row.action,
                "target": row.target,
                "detail": row.detail,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]
    }


@router.get("/health")
async def health(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    try:
        await session.execute(select(1))
        checks.append({"name": "database", "ok": True, "detail": "SELECT 1 succeeded"})
    except Exception as exc:
        checks.append({"name": "database", "ok": False, "detail": type(exc).__name__})
    store = get_store()
    try:
        await store.ping()
        checks.append({"name": "redis", "ok": True, "detail": "PING succeeded"})
    except Exception as exc:
        checks.append({"name": "redis", "ok": False, "detail": type(exc).__name__})
    worker = get_worker()
    checks.append(
        {"name": "queue_worker", "ok": worker.running, "detail": "running" if worker.running else "stopped"}
    )
    tenants = (await session.execute(select(func.count()).select_from(Tenant))).scalar_one()
    providers_count = (await session.execute(select(func.count()).select_from(Provider))).scalar_one()
    return {
        "status": "ok" if all(check["ok"] for check in checks) else "degraded",
        "checks": checks,
        "tenants": int(tenants),
        "providers": int(providers_count),
        "version": get_settings().version,
        "generated_at": utcnow().isoformat(),
    }


@router.get("/metrics-preview")
async def metrics_preview() -> dict[str, Any]:
    body, _ = render_metrics()
    return {"metrics": body.decode("utf-8")[:20000]}
