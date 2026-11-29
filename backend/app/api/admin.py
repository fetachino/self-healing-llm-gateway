"""Read-only analytics and safe operator actions for the dashboard."""

from __future__ import annotations

import math
from collections import defaultdict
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
from app.metrics import render_metrics
from app.models import (
    AuditLog,
    BreakerTransition,
    Provider,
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
from app.schemas import ProviderUpdate, RequestClassUpdate
from app.security import require_admin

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
    """Billable winner plus hedge cost; a cache hit has no upstream charge."""
    if row.cache_hit:
        return 0.0
    return float(row.cost_usd or 0.0) + float(row.hedge_cost_usd or 0.0)


def _combined_tokens(row: RequestRecord) -> int:
    return int(row.total_tokens or 0) + int(row.hedge_total_tokens or 0)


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
        hedge_tokens = int(row.hedge_total_tokens or 0)
        values = {
            "requests": 1,
            "tokens": int(row.total_tokens or 0) + hedge_tokens,
            "cost_usd": 0.0 if row.cache_hit else cost + hedge_cost,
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
            by_source[row.cost_source] += cost
            if hedge_cost:
                by_source[row.hedge_cost_source or "unavailable"] += hedge_cost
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
