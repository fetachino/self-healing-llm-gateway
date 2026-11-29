"""Deferred retry/backoff, dead-letter and shared Redis claim behavior."""

from __future__ import annotations

import asyncio
from datetime import UTC, timedelta

from app.config import get_settings
from app.db import get_session_factory
from app.errors import ErrorClass, GatewayError
from app.metrics import QUEUE_RETRIES
from app.models import QueueJob, Tenant, utcnow
from app.queue_service import (
    claim_next_job,
    claim_next_job_redis,
    enqueue,
    execute_job,
    get_worker,
)
from app.redis_state import get_store
from app.schemas import ChatCompletionRequest
from app.security import AuthContext


def _auth(tenant: Tenant, key_id: str) -> AuthContext:
    return AuthContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        api_key_id=key_id,
        rate_limit_rpm=60,
        daily_budget_usd=None,
        monthly_budget_usd=None,
        cache_enabled=True,
    )


async def _tenant(session) -> Tenant:
    tenant = Tenant(name="queue-retry-tenant")
    session.add(tenant)
    await session.commit()
    return tenant


def _body(content: str = "summarize this") -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="fast-chat",
        messages=[{"role": "user", "content": content}],
        deferred=True,
    )


class FailingRouter:
    async def complete(self, *args, **kwargs):
        raise GatewayError(
            "upstream exploded",
            code="provider_server_error",
            status_code=502,
            error_class=ErrorClass.SERVER_ERROR,
            retryable=True,
        )


async def test_redis_claim_is_shared_by_multiple_workers(client) -> None:
    await get_worker().stop()
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant = await _tenant(session)
        job = await enqueue(session, _auth(tenant, "key-a"), _body("one winner"), idempotency_key=None)

    async def claim():
        async with get_session_factory()() as worker_session:
            return await claim_next_job_redis(worker_session, settings)

    results = await asyncio.gather(claim(), claim())
    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert winners[0].id == job.id
    assert winners[0].attempts == 1


async def test_failed_job_uses_bounded_backoff_then_dead_letters(client, monkeypatch) -> None:
    await get_worker().stop()
    settings = get_settings().model_copy(update={"queue_max_attempts": 2})
    monkeypatch.setattr("app.queue_service.backoff_delay", lambda *args, **kwargs: 7.0)

    async with get_session_factory()() as session:
        tenant = await _tenant(session)
        job = await enqueue(
            session,
            _auth(tenant, "key-a"),
            _body("retry me"),
            idempotency_key=None,
            settings=settings,
        )
        claimed = await claim_next_job(session, settings)
        assert claimed is not None and claimed.id == job.id

    before_retries = QUEUE_RETRIES._value.get()  # type: ignore[attr-defined]
    await execute_job(claimed, FailingRouter())

    async with get_session_factory()() as session:
        fresh = await session.get(QueueJob, job.id, populate_existing=True)
        assert fresh is not None
        assert fresh.state == "pending" and fresh.attempts == 1
        assert fresh.last_error and fresh.last_error.startswith("server_error")
        due = fresh.next_attempt_at
        if due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        remaining = (due - utcnow()).total_seconds()
        assert 6.0 <= remaining <= 8.0
        assert await claim_next_job(session, settings) is None
        score = await get_store().client.zscore(settings.queue_redis_key, job.id)
        assert score is not None
        assert abs(float(score) - due.timestamp()) < 1.0
        fresh.next_attempt_at = utcnow() - timedelta(seconds=1)
        await session.commit()

    assert QUEUE_RETRIES._value.get() == before_retries + 1  # type: ignore[attr-defined]

    async with get_session_factory()() as session:
        retried = await claim_next_job(session, settings)
        assert retried is not None and retried.id == job.id and retried.attempts == 2
    await execute_job(retried, FailingRouter())

    async with get_session_factory()() as session:
        dead = await session.get(QueueJob, job.id, populate_existing=True)
        assert dead is not None and dead.state == "dead"
        assert dead.attempts == 2 and dead.completed_at is not None
        assert dead.last_error and dead.last_error.startswith("server_error")
        assert await claim_next_job(session, settings) is None
