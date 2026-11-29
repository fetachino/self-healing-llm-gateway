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
    RequestRecord,
    RoutingEvent,
    Tenant,
    utcnow,
)
from app.queue_service import get_worker, queue_depth
from app.redis_state import get_store
from app.routing.breaker import BreakerSnapshot, CircuitBreaker
from app.routing.engine import ADAPTERS
from app.routing.health import evaluate
from app.routing.registry import load_deployments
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
            "tokens": sum(int(row.total_tokens or 0) for row in live),
            "billable_requests": len(billable),
            "estimated_cost_usd": round(sum(float(row.cost_usd or 0.0) for row in billable), 6),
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
        bucket["tokens"] += int(row.total_tokens or 0)
        if not row.cache_hit:
            bucket["cost"] += float(row.cost_usd or 0.0)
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
    health = await store.health_snapshots(names)
    breakers = await CircuitBreaker(store).snapshots(names)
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
        status = evaluate(deployment.name, snapshot, breaker).status
        data.append(
            {
                **deployment.to_public_dict(),
                "health": {**snapshot, "status": status},
                "breaker": breaker.to_dict(),
                "recent": attempt_stats.get(
                    deployment.name, {"attempts": 0, "successes": 0, "failures": 0, "avg_latency_ms": 0.0}
                ),
                "adapter_ready": deployment.kind in ADAPTERS,
            }
        )
    return {"providers": data, "generated_at": utcnow().isoformat()}


@router.get("/breakers")
async def breakers(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    names = [item.name for item in await load_deployments(session, force=True)]
    snapshots = await CircuitBreaker(get_store()).snapshots(names)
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
        "breakers": {name: snapshot.to_dict() for name, snapshot in snapshots.items()},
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
    source: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(RequestRecord)
    if status:
        stmt = stmt.where(RequestRecord.status == status)
    if provider:
        stmt = stmt.where(RequestRecord.provider == provider)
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
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    since = utcnow() - timedelta(minutes=window_minutes)
    rows = (
        (
            await session.execute(
                select(RequestRecord).where(RequestRecord.started_at >= since, RequestRecord.source == "live")
            )
        )
        .scalars()
        .all()
    )
    by_provider: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"requests": 0, "cost_usd": 0.0, "tokens": 0}
    )
    by_model: dict[str, dict[str, Any]] = defaultdict(lambda: {"requests": 0, "cost_usd": 0.0, "tokens": 0})
    by_source: dict[str, float] = defaultdict(float)
    billable = [row for row in rows if not row.cache_hit]
    for row in rows:
        provider = row.provider or "none"
        by_provider[provider]["requests"] += 1
        by_provider[provider]["tokens"] += int(row.total_tokens or 0)
        model = row.public_model or "unknown"
        by_model[model]["requests"] += 1
        by_model[model]["tokens"] += int(row.total_tokens or 0)
        if row.cache_hit:
            continue
        cost = float(row.cost_usd or 0.0)
        by_provider[provider]["cost_usd"] += cost
        by_model[model]["cost_usd"] += cost
        by_source[row.cost_source] += cost
    return {
        "window_minutes": window_minutes,
        "totals": {
            "requests": len(rows),
            "billable_requests": len(billable),
            "estimated_cost_usd": round(sum(float(row.cost_usd or 0.0) for row in billable), 6),
            "tokens": sum(int(row.total_tokens or 0) for row in rows),
            "cache_savings_usd": round(sum(float(row.cost_usd or 0.0) for row in rows if row.cache_hit), 6),
            "provider_reported_usd": round(by_source.get("provider_reported", 0.0), 6),
            "gateway_estimated_usd": round(by_source.get("gateway_estimate", 0.0), 6),
            "unavailable_pricing_usd": round(by_source.get("unavailable", 0.0), 6),
        },
        "by_provider": [
            {"provider": key, **value, "cost_usd": round(value["cost_usd"], 6)}
            for key, value in sorted(by_provider.items(), key=lambda item: item[1]["cost_usd"], reverse=True)
        ],
        "by_model": [
            {"model": key, **value, "cost_usd": round(value["cost_usd"], 6)}
            for key, value in sorted(by_model.items(), key=lambda item: item[1]["cost_usd"], reverse=True)
        ],
        "note": (
            "Billable cost excludes cache hits; cache_savings_usd is the avoided cost. "
            "Costs are gateway estimates unless cost_source is provider_reported. Not billing data."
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
