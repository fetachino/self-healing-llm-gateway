"""Durable bounded queue for explicitly deferrable requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session_factory
from app.errors import ErrorClass, GatewayError, QueueFull
from app.metrics import QUEUE_DEPTH, QUEUE_ENQUEUED, QUEUE_REDIS_DUE, QUEUE_RETRIES
from app.models import QueueJob, Tenant, utcnow
from app.redis_state import StateStore, get_store
from app.routing.backoff import backoff_delay
from app.routing.engine import Router
from app.schemas import ChatCompletionRequest
from app.security import AuthContext

log = logging.getLogger(__name__)

TERMINAL_STATES = ("succeeded", "dead", "cancelled")


def _due_timestamp(value: datetime | None) -> float:
    """SQLite returns naive datetimes; they are UTC, not process-local time."""
    if value is None:
        return time.time()
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.timestamp()


def _canonical_payload(body: ChatCompletionRequest) -> dict[str, Any]:
    return body.model_dump(mode="json", exclude={"idempotency_key"})


def _payload_matches(existing: dict[str, Any], body: ChatCompletionRequest) -> bool:
    return {key: value for key, value in existing.items() if key != "idempotency_key"} == (
        _canonical_payload(body)
    )


def derive_idempotency_key(tenant_id: str, body: ChatCompletionRequest, explicit: str | None) -> str:
    if explicit:
        return explicit
    payload = json.dumps(_canonical_payload(body), sort_keys=True, default=str)
    digest = hashlib.sha256(f"{tenant_id}:{payload}".encode()).hexdigest()[:40]
    return f"auto-{digest}"


def _idempotency_conflict() -> GatewayError:
    return GatewayError(
        "This idempotency key was already used with a different deferred payload",
        code="idempotency_key_reused",
        status_code=422,
        error_class=ErrorClass.BAD_REQUEST,
    )


async def queue_depth(session: AsyncSession) -> dict[str, int]:
    rows = (await session.execute(select(QueueJob.state, func.count()).group_by(QueueJob.state))).all()
    return {str(state): int(count) for state, count in rows}


_SQLITE_ENQUEUE_LOCK = asyncio.Lock()


@asynccontextmanager
async def _queue_depth_lock(session: AsyncSession):
    """Serialize the depth check and insert.

    Postgres uses a transaction-scoped advisory lock, so every application replica
    observes the same limit. SQLite has no advisory locks; the process-local lock
    keeps the test fallback correct, but multi-process deployments must use
    PostgreSQL (documented in the operations guide).
    """
    dialect = session.bind.dialect.name if session.bind is not None else ""
    if dialect == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('shg:queue:enqueue'))"))
        yield
        return
    async with _SQLITE_ENQUEUE_LOCK:
        yield


async def enqueue(
    session: AsyncSession,
    auth: AuthContext,
    body: ChatCompletionRequest,
    *,
    idempotency_key: str | None,
    settings: Settings | None = None,
) -> QueueJob:
    settings = settings or get_settings()
    key = derive_idempotency_key(auth.tenant_id, body, idempotency_key)
    async with _queue_depth_lock(session):
        existing = (
            await session.execute(
                select(QueueJob).where(
                    QueueJob.tenant_id == auth.tenant_id,
                    QueueJob.idempotency_key == key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if not _payload_matches(existing.payload, body):
                raise _idempotency_conflict()
            if existing.state == "pending":
                await schedule_redis_job(existing.id, _due_timestamp(existing.next_attempt_at))
            return existing
        depth = await queue_depth(session)
        outstanding = depth.get("pending", 0) + depth.get("running", 0)
        if outstanding >= settings.queue_max_depth:
            raise QueueFull(outstanding, settings.queue_max_depth)
        tenant_outstanding = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(QueueJob)
                    .where(
                        QueueJob.tenant_id == auth.tenant_id,
                        QueueJob.state.in_(("pending", "running")),
                    )
                )
            ).scalar_one()
        )
        if tenant_outstanding >= settings.queue_max_depth_per_tenant:
            raise QueueFull(tenant_outstanding, settings.queue_max_depth_per_tenant)
        job = QueueJob(
            id=str(uuid4()),
            tenant_id=auth.tenant_id,
            api_key_id=auth.api_key_id,
            idempotency_key=key,
            state="pending",
            payload=_canonical_payload(body),
            attempts=0,
            max_attempts=settings.queue_max_attempts,
            next_attempt_at=utcnow(),
        )
        session.add(job)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            existing = (
                await session.execute(
                    select(QueueJob).where(
                        QueueJob.tenant_id == auth.tenant_id,
                        QueueJob.idempotency_key == key,
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                raise
            if not _payload_matches(existing.payload, body):
                raise _idempotency_conflict() from None
            if existing.state == "pending":
                await schedule_redis_job(existing.id, _due_timestamp(existing.next_attempt_at))
            return existing
    await session.refresh(job)
    QUEUE_ENQUEUED.inc()
    await schedule_redis_job(job.id, _due_timestamp(job.next_attempt_at))
    try:
        await get_store().notify_queue()
    except Exception:
        log.exception("failed to signal queue worker")
    return job


async def schedule_redis_job(job_id: str, due_at: float | None = None) -> None:
    """Best-effort index update. PostgreSQL remains authoritative."""
    settings = get_settings()
    try:
        await get_store().queue_schedule(
            job_id, float(due_at if due_at is not None else time.time()), settings.queue_redis_key
        )
    except Exception:
        log.warning(
            "Redis queue index unavailable; PostgreSQL fallback will reconcile",
            extra={"extra_fields": {"job_id": job_id}},
        )


async def reconcile_queue_index(session: AsyncSession, settings: Settings) -> int:
    """Rebuild the due index from pending PostgreSQL rows.

    Called at startup and periodically. It makes Redis loss recoverable without
    making Redis the source of truth, and it also indexes scheduled retries.
    """
    rows = (
        await session.execute(
            select(QueueJob.id, QueueJob.next_attempt_at).where(QueueJob.state == "pending")
        )
    ).all()
    for job_id, due_at in rows:
        await schedule_redis_job(job_id, _due_timestamp(due_at))
    with suppress(Exception):
        QUEUE_REDIS_DUE.set(await get_store().queue_size(settings.queue_redis_key))
    return len(rows)


async def recover_stale_jobs(session: AsyncSession, settings: Settings) -> int:
    """Requeue only jobs whose lease has actually expired.

    The legacy updated_at cutoff still covers running rows created before the
    lease migration. A live worker renews its lease every third of the lease
    interval, so an in-flight job is never recovered merely because it is slow.
    """
    now = utcnow()
    legacy_cutoff = now - timedelta(seconds=max(300, settings.request_timeout_seconds * 4))
    stale = or_(
        QueueJob.lease_expires_at < now,
        (QueueJob.lease_expires_at.is_(None)) & (QueueJob.updated_at < legacy_cutoff),
    )
    # Conditional updates re-check the lease at write time. A worker that renews
    # between the scan and the update therefore keeps ownership; recovery cannot
    # clobber a live claim based on a stale read.
    requeued = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.state == "running",
            QueueJob.attempts < QueueJob.max_attempts,
            stale,
        )
        .values(
            state="pending",
            next_attempt_at=now,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    dead = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.state == "running",
            QueueJob.attempts >= QueueJob.max_attempts,
            stale,
        )
        .values(
            state="dead",
            last_error="worker lost after exhausting delivery attempts",
            completed_at=now,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return int(requeued.rowcount or 0) + int(dead.rowcount or 0)


async def _claim_job(session: AsyncSession, job: QueueJob, settings: Settings) -> QueueJob | None:
    """Compare-and-swap one row from pending to running.

    Even on SQLite, two workers may select the same pending row; only the update
    that still sees state=pending wins. The lease token fences later writes.
    """
    now = utcnow()
    lease_expires = now + timedelta(seconds=max(30, settings.queue_lease_seconds))
    token = str(uuid4())
    owner = f"{os.getpid()}:{uuid4()}"
    result = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.id == job.id,
            QueueJob.state == "pending",
            QueueJob.next_attempt_at <= now,
        )
        .values(
            state="running",
            attempts=QueueJob.attempts + 1,
            lease_owner=owner,
            lease_token=token,
            lease_expires_at=lease_expires,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        return None
    await session.commit()
    return await session.get(QueueJob, job.id, populate_existing=True)


async def claim_next_job(session: AsyncSession, settings: Settings | None = None) -> QueueJob | None:
    """Claim one due job directly from PostgreSQL (fallback and tests).

    Postgres uses SKIP LOCKED so parallel workers never double-claim. The lease
    token prevents a worker whose lease expired from committing a result after
    another worker has reclaimed the job.
    """
    settings = settings or get_settings()
    now = utcnow()
    dialect = session.bind.dialect.name if session.bind is not None else ""
    stmt = (
        select(QueueJob)
        .where(QueueJob.state == "pending", QueueJob.next_attempt_at <= now)
        .order_by(QueueJob.next_attempt_at)
        .limit(1)
    )
    if dialect == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        if dialect == "postgresql":
            await session.rollback()
        return None
    return await _claim_job(session, job, settings)


async def claim_next_job_redis(session: AsyncSession, settings: Settings | None = None) -> QueueJob | None:
    """Claim the earliest due job through Redis, falling back to PostgreSQL.

    Redis is the hot scheduling/claim path. A Redis outage must not stop deferred
    work: when the index is unavailable the worker reverts to a durable
    PostgreSQL scan. Jobs popped from Redis are still claimed with a conditional
    database update, so an expired or duplicate index entry cannot double-run.
    """
    settings = settings or get_settings()
    try:
        # Pop exactly one ID. The Lua script removes every ID it returns, so
        # popping a batch and claiming only the first would strand the rest
        # until the next reconciliation pass.
        due_ids = await get_store().queue_pop_due(settings.queue_redis_key, time.time(), limit=1)
    except Exception:
        log.warning("Redis queue unavailable; falling back to PostgreSQL")
        return await claim_next_job(session, settings)
    for job_id in due_ids:
        job = await session.get(QueueJob, job_id)
        if job is None or job.state != "pending":
            continue
        claimed = await _claim_job(session, job, settings)
        if claimed is not None:
            return claimed
    return None


async def renew_lease(session: AsyncSession, job_id: str, token: str, lease_seconds: int) -> bool:
    """Extend a lease only for its current owner; lost ownership returns False."""
    now = utcnow()
    result = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.id == job_id,
            QueueJob.state == "running",
            QueueJob.lease_token == token,
        )
        .values(lease_expires_at=now + timedelta(seconds=max(30, lease_seconds)), updated_at=now)
    )
    await session.commit()
    return bool(result.rowcount)


async def release_lease(session: AsyncSession, job_id: str, token: str, error: str | None = None) -> bool:
    """Return a claimed job to pending (or dead) without clobbering a newer owner."""
    now = utcnow()
    pending_values: dict[str, Any] = {
        "state": "pending",
        "next_attempt_at": now,
        "lease_owner": None,
        "lease_token": None,
        "lease_expires_at": None,
        "updated_at": now,
    }
    if error:
        pending_values["last_error"] = error[:1000]
    result = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.id == job_id,
            QueueJob.state == "running",
            QueueJob.lease_token == token,
            QueueJob.attempts < QueueJob.max_attempts,
        )
        .values(**pending_values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount:
        await session.commit()
        return True
    dead = await session.execute(
        update(QueueJob)
        .where(
            QueueJob.id == job_id,
            QueueJob.state == "running",
            QueueJob.lease_token == token,
            QueueJob.attempts >= QueueJob.max_attempts,
        )
        .values(
            state="dead",
            last_error=(error or "worker stopped before completion")[:1000],
            completed_at=now,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return bool(dead.rowcount)


def success_envelope(job_id: str, outcome: Any, created: int) -> dict[str, Any]:
    hedge = outcome.hedge
    return {
        "id": job_id,
        "object": "chat.completion",
        "created": created,
        "model": outcome.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": outcome.content},
                "finish_reason": outcome.finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": outcome.usage.input_tokens,
            "completion_tokens": outcome.usage.output_tokens,
            "total_tokens": outcome.usage.total_tokens,
        },
        "gateway": {
            "request_id": outcome.request_id,
            "provider": outcome.provider,
            "served_model": outcome.served_model,
            "attempts": outcome.attempts,
            "failovers": outcome.failovers,
            "latency_ms": round(outcome.latency_ms, 2),
            "cache_hit": outcome.cache_hit,
            "deferred": True,
            "routing_outcome": outcome.routing_outcome,
            "feature": outcome.feature,
            "request_class": outcome.request_class,
            "routing_reason": outcome.routing_reason,
            "cost": {
                **outcome.cost.to_dict(),
                "retry_usd": round(outcome.retry_cost_usd, 8),
                "hedge_usd": round(hedge.cost.usd if hedge is not None else 0.0, 8),
            },
            "hedge": (
                {
                    "provider": hedge.provider,
                    "outcome": hedge.outcome,
                    "latency_ms": round(hedge.latency_ms, 2),
                    "usage": {
                        "prompt_tokens": hedge.usage.input_tokens,
                        "completion_tokens": hedge.usage.output_tokens,
                        "total_tokens": hedge.usage.total_tokens,
                    },
                    "cost": hedge.cost.to_dict(),
                }
                if hedge is not None
                else None
            ),
            "billable_cost_usd": 0.0
            if outcome.cache_hit
            else round(
                outcome.cost.usd + outcome.retry_cost_usd + (hedge.cost.usd if hedge is not None else 0.0),
                8,
            ),
            "billable_tokens": 0
            if outcome.cache_hit
            else outcome.usage.total_tokens
            + outcome.retry_tokens
            + (hedge.usage.total_tokens if hedge is not None else 0),
        },
    }


async def _renew_until_cancelled(job_id: str, token: str, lease_seconds: int) -> None:
    interval = max(5.0, lease_seconds / 3)
    while True:
        await asyncio.sleep(interval)
        async with get_session_factory()() as heartbeat:
            ok = await renew_lease(heartbeat, job_id, token, lease_seconds)
        if not ok:
            log.warning(
                "queue lease lost; result will be fenced",
                extra={"extra_fields": {"job_id": job_id}},
            )
            return


async def execute_job(job: QueueJob, router: Router) -> None:
    """Run a claimed job to a terminal state, renewing and fencing its lease."""
    settings = get_settings()
    token = job.lease_token
    if not token:
        log.error("claimed job has no lease token", extra={"extra_fields": {"job_id": job.id}})
        return
    renewal = asyncio.create_task(
        _renew_until_cancelled(job.id, token, settings.queue_lease_seconds),
        name=f"queue-lease-{job.id}",
    )
    try:
        async with get_session_factory()() as session:
            tenant = await session.get(Tenant, job.tenant_id)
            if tenant is None:
                await release_lease(session, job.id, token, "tenant no longer exists")
                return
            auth = AuthContext(
                tenant_id=tenant.id,
                tenant_name=tenant.name,
                api_key_id=job.api_key_id or "",
                rate_limit_rpm=tenant.rate_limit_rpm,
                daily_budget_usd=tenant.daily_budget_usd,
                monthly_budget_usd=tenant.monthly_budget_usd,
                cache_enabled=tenant.cache_enabled,
            )
            body = ChatCompletionRequest.model_validate(job.payload)
            request_id = str(uuid4())
            try:
                outcome = await router.complete(
                    session,
                    auth,
                    body,
                    request_id=request_id,
                    source="live",
                    deferred=True,
                    idempotency_key=job.idempotency_key,
                )
            except GatewayError as exc:
                now = utcnow()
                error_text = f"{exc.error_class}: {exc.message}"[:1000]
                retry_at = now + timedelta(
                    seconds=backoff_delay(
                        job.attempts,
                        base_seconds=settings.queue_base_backoff_seconds,
                        max_seconds=settings.queue_max_backoff_seconds,
                    )
                )
                pending = await session.execute(
                    update(QueueJob)
                    .where(
                        QueueJob.id == job.id,
                        QueueJob.state == "running",
                        QueueJob.lease_token == token,
                        QueueJob.attempts < QueueJob.max_attempts,
                    )
                    .values(
                        state="pending",
                        last_error=error_text,
                        request_id=request_id,
                        next_attempt_at=retry_at,
                        lease_owner=None,
                        lease_token=None,
                        lease_expires_at=None,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if pending.rowcount:
                    status = "pending"
                else:
                    dead = await session.execute(
                        update(QueueJob)
                        .where(
                            QueueJob.id == job.id,
                            QueueJob.state == "running",
                            QueueJob.lease_token == token,
                            QueueJob.attempts >= QueueJob.max_attempts,
                        )
                        .values(
                            state="dead",
                            last_error=error_text,
                            request_id=request_id,
                            completed_at=now,
                            lease_owner=None,
                            lease_token=None,
                            lease_expires_at=None,
                            updated_at=now,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if not dead.rowcount:
                        await session.rollback()
                        log.warning(
                            "discarding deferred result after losing lease",
                            extra={"request_id": request_id, "extra_fields": {"job_id": job.id}},
                        )
                        return
                    status = "dead"
                await session.commit()
                if status == "pending":
                    QUEUE_RETRIES.inc()
                    await schedule_redis_job(job.id, _due_timestamp(retry_at))
                log.warning(
                    "deferred job failed",
                    extra={
                        "request_id": request_id,
                        "status": status,
                        "extra_fields": {
                            "job_id": job.id,
                            "attempts": job.attempts,
                            "error": exc.message[:200],
                        },
                    },
                )
                if status == "pending":
                    with suppress(Exception):
                        await get_store().notify_queue()
                return
            envelope = success_envelope(job.id, outcome, int(time.time()))
            done = await session.execute(
                update(QueueJob)
                .where(
                    QueueJob.id == job.id,
                    QueueJob.state == "running",
                    QueueJob.lease_token == token,
                )
                .values(
                    state="succeeded",
                    response=envelope,
                    request_id=outcome.request_id,
                    completed_at=utcnow(),
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            if not done.rowcount:
                await session.rollback()
                log.warning(
                    "discarding deferred result after losing lease",
                    extra={"request_id": request_id, "extra_fields": {"job_id": job.id}},
                )
                return
            await session.commit()
    finally:
        renewal.cancel()
        with suppress(asyncio.CancelledError):
            await renewal


class QueueWorker:
    def __init__(self, router: Router, store: StateStore | None = None) -> None:
        self.router = router
        self.store = store or get_store()
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        self.running = False

    async def start(self) -> None:
        if self.running:
            return
        self._stop = asyncio.Event()
        settings = get_settings()
        async with get_session_factory()() as session:
            recovered = await recover_stale_jobs(session, settings)
            if recovered:
                log.warning("recovered stale queue jobs", extra={"extra_fields": {"count": recovered}})
            await reconcile_queue_index(session, settings)
        self.running = True
        for index in range(max(1, settings.queue_worker_concurrency)):
            self._tasks.append(asyncio.create_task(self._loop(index), name=f"queue-worker-{index}"))
        log.info("queue worker started", extra={"extra_fields": {"workers": len(self._tasks)}})

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.running = False
        log.info("queue worker stopped")

    async def _loop(self, index: int) -> None:
        settings = get_settings()
        last_reconcile = 0.0
        last_recovery = 0.0
        while not self._stop.is_set():
            try:
                worked = await self._tick()
                await self._refresh_depth()
                if time.monotonic() - last_recovery >= settings.queue_stale_recovery_seconds:
                    async with get_session_factory()() as session:
                        recovered = await recover_stale_jobs(session, settings)
                    if recovered:
                        log.warning(
                            "recovered stale queue jobs",
                            extra={"extra_fields": {"count": recovered, "worker": index}},
                        )
                    last_recovery = time.monotonic()
                if time.monotonic() - last_reconcile >= settings.queue_redis_reconcile_seconds:
                    async with get_session_factory()() as session:
                        await reconcile_queue_index(session, settings)
                    last_reconcile = time.monotonic()
                if worked:
                    await asyncio.sleep(0.01)
                    continue
                await self._wait(settings.queue_poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("queue worker loop error", extra={"extra_fields": {"worker": index}})
                await asyncio.sleep(1.0)

    async def _wait(self, wait_seconds: float) -> None:
        """Wake on a Redis enqueue signal, the stop event, or the poll timeout."""
        stop_task = asyncio.create_task(self._stop.wait())
        signal_task = asyncio.create_task(self.store.wait_for_queue_signal(wait_seconds))
        try:
            done, _ = await asyncio.wait(
                {stop_task, signal_task},
                timeout=max(0.2, wait_seconds),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                with suppress(asyncio.CancelledError, Exception):
                    task.result()
        finally:
            # The loop task is cancelled during shutdown; without this the BRPOP
            # helper outlives the event loop and triggers aiosqlite/redis teardown
            # noise (and can hide real failures in CI).
            for task in (stop_task, signal_task):
                task.cancel()
            await asyncio.gather(stop_task, signal_task, return_exceptions=True)

    async def _tick(self) -> bool:
        settings = get_settings()
        async with get_session_factory()() as session:
            job = await claim_next_job_redis(session, settings)
        if job is None:
            return False
        token = job.lease_token
        if not token:
            return False
        try:
            await execute_job(job, self.router)
        except asyncio.CancelledError:
            async with get_session_factory()() as session:
                with suppress(Exception):
                    await release_lease(session, job.id, token, "worker stopped during execution")
                with suppress(Exception):
                    await schedule_redis_job(job.id)
            raise
        except Exception:
            log.exception("deferred job execution crashed")
            async with get_session_factory()() as session:
                with suppress(Exception):
                    await release_lease(session, job.id, token, "worker crashed while executing job")
                with suppress(Exception):
                    await schedule_redis_job(job.id)
        return True

    async def _refresh_depth(self) -> None:
        async with get_session_factory()() as session:
            depth = await queue_depth(session)
        for state in ("pending", "running", "succeeded", "dead", "cancelled"):
            QUEUE_DEPTH.labels(state=state).set(depth.get(state, 0))
        with suppress(Exception):
            QUEUE_REDIS_DUE.set(await get_store().queue_size(get_settings().queue_redis_key))


_WORKER: QueueWorker | None = None


def get_worker() -> QueueWorker:
    global _WORKER
    if _WORKER is None:
        _WORKER = QueueWorker(Router())
    return _WORKER


def reset_worker() -> None:
    global _WORKER
    _WORKER = None
