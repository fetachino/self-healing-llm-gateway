from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from app.config import get_settings
from app.db import get_session_factory
from app.errors import GatewayError, QueueFull
from app.models import QueueJob, Tenant, utcnow
from app.queue_service import (
    claim_next_job,
    claim_next_job_redis,
    enqueue,
    get_worker,
    reconcile_queue_index,
    recover_stale_jobs,
    release_lease,
    renew_lease,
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


async def _tenants(session) -> tuple[Tenant, Tenant]:
    first = Tenant(name="queue-tenant-a")
    second = Tenant(name="queue-tenant-b")
    session.add_all([first, second])
    await session.commit()
    return first, second


def _body(content: str = "summarize this") -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="fast-chat",
        messages=[{"role": "user", "content": content}],
        deferred=True,
    )


async def test_same_idempotency_key_is_scoped_per_tenant(client) -> None:
    async with get_session_factory()() as session:
        first, second = await _tenants(session)
        first_job = await enqueue(session, _auth(first, "key-a"), _body(), idempotency_key="shared-key")
        second_job = await enqueue(session, _auth(second, "key-b"), _body(), idempotency_key="shared-key")
        assert first_job.id != second_job.id
        assert first_job.tenant_id != second_job.tenant_id


async def test_same_key_with_different_payload_is_rejected(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        auth = _auth(tenant, "key-a")
        await enqueue(session, auth, _body("first payload"), idempotency_key="reused-key")
        with pytest.raises(GatewayError) as exc_info:
            await enqueue(session, auth, _body("different payload"), idempotency_key="reused-key")
        assert exc_info.value.code == "idempotency_key_reused"
        assert exc_info.value.status_code == 422


async def test_per_tenant_queue_depth_is_enforced(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        auth = _auth(tenant, "key-a")
        settings = get_settings().model_copy(update={"queue_max_depth_per_tenant": 1})
        await enqueue(session, auth, _body("first"), idempotency_key=None, settings=settings)
        with pytest.raises(QueueFull) as exc_info:
            await enqueue(session, auth, _body("second"), idempotency_key=None, settings=settings)
        assert exc_info.value.status_code == 429


async def test_same_key_with_same_payload_returns_existing_job(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        auth = _auth(tenant, "key-a")
        first = await enqueue(session, auth, _body(), idempotency_key="stable-key")
        second = await enqueue(session, auth, _body(), idempotency_key="stable-key")
        assert first.id == second.id


async def test_concurrent_enqueue_cannot_exceed_global_depth(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        tenant_id = tenant.id
    settings = get_settings().model_copy(update={"queue_max_depth": 1, "queue_max_depth_per_tenant": 10})

    async def enqueue_one(content: str):
        async with get_session_factory()() as session:
            fresh = await session.get(Tenant, tenant_id)
            assert fresh is not None
            return await enqueue(
                session, _auth(fresh, "key-a"), _body(content), idempotency_key=None, settings=settings
            )

    results = await asyncio.gather(enqueue_one("one"), enqueue_one("two"), return_exceptions=True)
    successes = [item for item in results if not isinstance(item, BaseException)]
    failures = [item for item in results if isinstance(item, QueueFull)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results


async def test_active_lease_is_not_recovered(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = QueueJob(
            tenant_id=tenant.id,
            api_key_id="key-a",
            idempotency_key="active-lease",
            state="running",
            payload=_body().model_dump(mode="json"),
            attempts=1,
            max_attempts=5,
            lease_owner="worker-a",
            lease_token="token-a",
            lease_expires_at=utcnow() + timedelta(minutes=5),
            updated_at=utcnow() - timedelta(hours=1),
        )
        session.add(job)
        await session.commit()
        assert await recover_stale_jobs(session, get_settings()) == 0
        fresh = await session.get(QueueJob, job.id, populate_existing=True)
        assert fresh is not None and fresh.state == "running" and fresh.lease_token == "token-a"


async def test_expired_lease_is_recovered(client) -> None:
    await get_worker().stop()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = QueueJob(
            tenant_id=tenant.id,
            api_key_id="key-a",
            idempotency_key="expired-lease",
            state="running",
            payload=_body().model_dump(mode="json"),
            attempts=1,
            max_attempts=5,
            lease_owner="worker-a",
            lease_token="token-a",
            lease_expires_at=utcnow() - timedelta(seconds=1),
        )
        session.add(job)
        await session.commit()
        assert await recover_stale_jobs(session, get_settings()) == 1
        fresh = await session.get(QueueJob, job.id, populate_existing=True)
        assert fresh is not None and fresh.state == "pending"
        assert fresh.lease_owner is None and fresh.lease_token is None and fresh.lease_expires_at is None


async def test_expired_lease_with_no_attempts_left_is_dead_lettered(client) -> None:
    await get_worker().stop()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = QueueJob(
            tenant_id=tenant.id,
            api_key_id="key-a",
            idempotency_key="expired-exhausted",
            state="running",
            payload=_body().model_dump(mode="json"),
            attempts=3,
            max_attempts=3,
            lease_owner="worker-a",
            lease_token="token-a",
            lease_expires_at=utcnow() - timedelta(seconds=1),
        )
        session.add(job)
        await session.commit()
        assert await recover_stale_jobs(session, get_settings()) == 1
        fresh = await session.get(QueueJob, job.id, populate_existing=True)
        assert fresh is not None and fresh.state == "dead"
        assert fresh.last_error == "worker lost after exhausting delivery attempts"
        assert fresh.lease_owner is None and fresh.lease_token is None


async def test_stale_owner_cannot_release_a_reclaimed_job(client) -> None:
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = QueueJob(
            tenant_id=tenant.id,
            api_key_id="key-a",
            idempotency_key="fenced-lease",
            state="pending",
            payload=_body().model_dump(mode="json"),
            attempts=0,
            max_attempts=5,
        )
        session.add(job)
        await session.commit()
        claimed = await claim_next_job(session, get_settings())
        assert claimed is not None and claimed.lease_token
        token = claimed.lease_token
        assert await renew_lease(session, claimed.id, token, 60) is True
        claimed.lease_token = "new-owner-token"
        claimed.lease_owner = "worker-b"
        await session.commit()
        assert await release_lease(session, claimed.id, token, "stale worker") is False
        fresh = await session.get(QueueJob, claimed.id, populate_existing=True)
        assert fresh is not None and fresh.state == "running"
        assert fresh.lease_token == "new-owner-token"


async def test_enqueue_indexes_due_job_in_redis_and_claim_removes_it(client) -> None:
    await get_worker().stop()
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = await enqueue(session, _auth(tenant, "key-a"), _body("redis claim"), idempotency_key=None)
        store = get_store()
        assert await store.queue_size(settings.queue_redis_key) == 1
        score = await store.client.zscore(settings.queue_redis_key, job.id)
        assert score is not None
        claimed = await claim_next_job_redis(session, settings)
        assert claimed is not None and claimed.id == job.id
        assert claimed.state == "running"
        assert await store.queue_size(settings.queue_redis_key) == 0


async def test_redis_claim_does_not_strand_other_due_jobs(client) -> None:
    await get_worker().stop()
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        first = await enqueue(session, _auth(tenant, "key-a"), _body("redis first"), idempotency_key=None)
        second = await enqueue(session, _auth(tenant, "key-a"), _body("redis second"), idempotency_key=None)
        store = get_store()
        assert await store.queue_size(settings.queue_redis_key) == 2
        claimed = await claim_next_job_redis(session, settings)
        assert claimed is not None and claimed.id == first.id
        assert await store.queue_size(settings.queue_redis_key) == 1
        claimed = await claim_next_job_redis(session, settings)
        assert claimed is not None and claimed.id == second.id
        assert await store.queue_size(settings.queue_redis_key) == 0


async def test_redis_outage_falls_back_to_postgres_durable_claim(client, monkeypatch) -> None:
    await get_worker().stop()
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = await enqueue(session, _auth(tenant, "key-a"), _body("redis outage"), idempotency_key=None)

        async def unavailable(*args, **kwargs):
            raise ConnectionError("redis offline")

        monkeypatch.setattr(get_store(), "queue_pop_due", unavailable)
        claimed = await claim_next_job_redis(session, settings)
        assert claimed is not None and claimed.id == job.id
        assert claimed.state == "running"


async def test_reconcile_rebuilds_lost_redis_index_from_postgres(client) -> None:
    await get_worker().stop()
    settings = get_settings()
    async with get_session_factory()() as session:
        tenant, _ = await _tenants(session)
        job = await enqueue(session, _auth(tenant, "key-a"), _body("rebuild index"), idempotency_key=None)
        store = get_store()
        await store.client.delete(settings.queue_redis_key)
        assert await store.queue_size(settings.queue_redis_key) == 0
        rebuilt = await reconcile_queue_index(session, settings)
        assert rebuilt == 1
        assert await store.queue_size(settings.queue_redis_key) == 1
        claimed = await claim_next_job_redis(session, settings)
        assert claimed is not None and claimed.id == job.id


async def test_worker_sweeps_expired_leases_without_restart(monkeypatch) -> None:
    from app import queue_service as queue_module

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    settings = get_settings().model_copy(
        update={"queue_stale_recovery_seconds": 0.0, "queue_redis_reconcile_seconds": 999.0}
    )
    recoveries = 0

    async def fake_recover(session, active_settings) -> int:
        nonlocal recoveries
        recoveries += 1
        if recoveries >= 2:
            worker._stop.set()
        return 0

    async def fake_reconcile(session, active_settings) -> int:
        return 0

    async def fake_tick() -> bool:
        return False

    async def fake_refresh() -> None:
        return None

    async def fake_wait(_: float) -> None:
        return None

    monkeypatch.setattr(queue_module, "get_settings", lambda: settings)
    monkeypatch.setattr(queue_module, "get_session_factory", lambda: lambda: SessionContext())
    monkeypatch.setattr(queue_module, "recover_stale_jobs", fake_recover)
    monkeypatch.setattr(queue_module, "reconcile_queue_index", fake_reconcile)
    worker = queue_module.QueueWorker(router=None, store=object())
    worker._tick = fake_tick  # type: ignore[method-assign]
    worker._refresh_depth = fake_refresh  # type: ignore[method-assign]
    worker._wait = fake_wait  # type: ignore[method-assign]
    await asyncio.wait_for(worker._loop(0), timeout=2.0)
    assert recoveries == 2
