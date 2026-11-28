"""Durable bounded queue for explicitly deferrable requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import suppress
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session_factory
from app.errors import GatewayError, QueueFull
from app.metrics import QUEUE_DEPTH, QUEUE_ENQUEUED
from app.models import QueueJob, Tenant, utcnow
from app.redis_state import StateStore, get_store
from app.routing.backoff import backoff_delay
from app.routing.engine import Router
from app.schemas import ChatCompletionRequest
from app.security import AuthContext

log = logging.getLogger(__name__)

TERMINAL_STATES = ("succeeded", "dead", "cancelled")


def derive_idempotency_key(tenant_id: str, body: ChatCompletionRequest, explicit: str | None) -> str:
    if explicit:
        return explicit
    payload = json.dumps(body.model_dump(exclude={"idempotency_key"}), sort_keys=True, default=str)
    digest = hashlib.sha256(f"{tenant_id}:{payload}".encode()).hexdigest()[:40]
    return f"auto-{digest}"


async def queue_depth(session: AsyncSession) -> dict[str, int]:
    rows = (await session.execute(select(QueueJob.state, func.count()).group_by(QueueJob.state))).all()
    return {str(state): int(count) for state, count in rows}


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
    existing = (
        await session.execute(
            select(QueueJob).where(
                QueueJob.tenant_id == auth.tenant_id,
                QueueJob.idempotency_key == key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    depth = await queue_depth(session)
    outstanding = depth.get("pending", 0) + depth.get("running", 0)
    if outstanding >= settings.queue_max_depth:
        raise QueueFull(outstanding, settings.queue_max_depth)
    job = QueueJob(
        id=str(uuid4()),
        tenant_id=auth.tenant_id,
        api_key_id=auth.api_key_id,
        idempotency_key=key,
        state="pending",
        payload=body.model_dump(mode="json"),
        attempts=0,
        max_attempts=settings.queue_max_attempts,
        next_attempt_at=utcnow(),
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    QUEUE_ENQUEUED.inc()
    try:
        await get_store().notify_queue()
    except Exception:
        log.exception("failed to signal queue worker")
    return job


async def recover_stale_jobs(session: AsyncSession, settings: Settings) -> int:
    cutoff = utcnow() - timedelta(seconds=max(300, settings.request_timeout_seconds * 4))
    result = await session.execute(
        update(QueueJob)
        .where(QueueJob.state == "running", QueueJob.updated_at < cutoff)
        .values(state="pending", next_attempt_at=utcnow())
    )
    await session.commit()
    return int(result.rowcount or 0)


async def claim_next_job(session: AsyncSession) -> QueueJob | None:
    """Claim one due job. Postgres uses SKIP LOCKED so parallel workers never double-claim."""
    dialect = session.bind.dialect.name if session.bind is not None else ""
    if dialect == "postgresql":
        stmt = (
            select(QueueJob)
            .where(QueueJob.state == "pending", QueueJob.next_attempt_at <= utcnow())
            .order_by(QueueJob.next_attempt_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job = (await session.execute(stmt)).scalar_one_or_none()
        if job is None:
            await session.rollback()
            return None
        job.state = "running"
        job.attempts += 1
        await session.commit()
        return job

    stmt = (
        select(QueueJob)
        .where(QueueJob.state == "pending", QueueJob.next_attempt_at <= utcnow())
        .order_by(QueueJob.next_attempt_at)
        .limit(1)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        return None
    job.state = "running"
    job.attempts += 1
    await session.commit()
    return job


def success_envelope(job_id: str, outcome: Any, created: int) -> dict[str, Any]:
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
            "cost": outcome.cost.to_dict(),
        },
    }


async def execute_job(job: QueueJob, router: Router) -> None:
    """Run a claimed job to a terminal state, retrying with jittered backoff."""
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant = await session.get(Tenant, job.tenant_id)
        if tenant is None:
            job.state = "dead"
            job.last_error = "tenant no longer exists"
            job.completed_at = utcnow()
            await session.commit()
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
            )
        except GatewayError as exc:
            job = await session.get(QueueJob, job.id) or job
            job.last_error = f"{exc.error_class}: {exc.message}"[:1000]
            job.request_id = request_id
            if job.attempts >= job.max_attempts:
                job.state = "dead"
                job.completed_at = utcnow()
            else:
                job.state = "pending"
                delay = backoff_delay(
                    job.attempts,
                    base_seconds=settings.queue_base_backoff_seconds,
                    max_seconds=settings.queue_max_backoff_seconds,
                )
                job.next_attempt_at = utcnow() + timedelta(seconds=delay)
            job.updated_at = utcnow()
            await session.commit()
            log.warning(
                "deferred job failed",
                extra={
                    "request_id": request_id,
                    "status": job.state,
                    "extra_fields": {"job_id": job.id, "attempts": job.attempts, "error": exc.message[:200]},
                },
            )
            if job.state == "pending":
                with suppress(Exception):
                    await get_store().notify_queue()
            return
        envelope = success_envelope(job.id, outcome, int(time.time()))
        job = await session.get(QueueJob, job.id) or job
        job.state = "succeeded"
        job.response = envelope
        job.request_id = outcome.request_id
        job.completed_at = utcnow()
        job.updated_at = utcnow()
        await session.commit()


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
        settings = get_settings()
        async with get_session_factory()() as session:
            recovered = await recover_stale_jobs(session, settings)
            if recovered:
                log.warning("recovered stale queue jobs", extra={"extra_fields": {"count": recovered}})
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
        while not self._stop.is_set():
            try:
                await self._tick()
                await self._refresh_depth()
                async with get_session_factory()() as session:
                    has_due = (
                        await session.execute(
                            select(func.count())
                            .select_from(QueueJob)
                            .where(QueueJob.state == "pending", QueueJob.next_attempt_at <= utcnow())
                        )
                    ).scalar_one()
                if has_due:
                    await asyncio.sleep(0.05)
                    continue
                await self._wait(settings.queue_poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("queue worker loop error", extra={"extra_fields": {"worker": index}})
                await asyncio.sleep(1.0)

    async def _wait(self, wait_seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=max(0.2, wait_seconds))

    async def _tick(self) -> None:
        async with get_session_factory()() as session:
            job = await claim_next_job(session)
        if job is None:
            return
        try:
            await execute_job(job, self.router)
        except Exception:
            log.exception("deferred job execution crashed")
            async with get_session_factory()() as session:
                fresh = await session.get(QueueJob, job.id)
                if fresh is not None and fresh.state == "running":
                    fresh.state = "dead"
                    fresh.last_error = "worker crashed while executing job"
                    fresh.completed_at = utcnow()
                    await session.commit()

    async def _refresh_depth(self) -> None:
        async with get_session_factory()() as session:
            depth = await queue_depth(session)
        for state in ("pending", "running", "succeeded", "dead", "cancelled"):
            QUEUE_DEPTH.labels(state=state).set(depth.get(state, 0))


_WORKER: QueueWorker | None = None


def get_worker() -> QueueWorker:
    global _WORKER
    if _WORKER is None:
        _WORKER = QueueWorker(Router())
    return _WORKER


def reset_worker() -> None:
    global _WORKER
    _WORKER = None
