from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from app.budget import (
    _heartbeat_loop,
    estimate_reservation_usd,
    release_budget,
    release_budget_durably,
    renew_budget,
    reserve_budget,
)
from app.db import get_session_factory
from app.errors import BudgetExceeded
from app.models import BudgetHold, FeatureBudget, RequestRecord, Tenant, utcnow
from app.providers.base import Deployment
from app.redis_state import get_store
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from sqlalchemy import select, update


def _deployment() -> Deployment:
    return Deployment(
        id="expensive",
        name="expensive",
        kind="mock",
        public_model="budget-test",
        model="expensive-v1",
        litellm_model=None,
        api_base=None,
        api_key_env=None,
        priority=1,
        weight=1.0,
        timeout_seconds=30.0,
        input_price_per_mtok=1000.0,
        output_price_per_mtok=1000.0,
        context_window=100_000,
        supports_streaming=True,
        supports_tools=False,
    )


def _auth(tenant: Tenant, daily: float | None = 1.5) -> AuthContext:
    return AuthContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        api_key_id="test-key",
        rate_limit_rpm=120,
        daily_budget_usd=daily,
        monthly_budget_usd=None,
        cache_enabled=True,
    )


def _body(max_tokens: int = 1_000, feature: str | None = None) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="budget-test",
        messages=[{"role": "user", "content": "reserve a lot"}],
        max_tokens=max_tokens,
        feature=feature or "default",
    )


def test_reservation_covers_every_possible_attempt() -> None:
    body = _body(max_tokens=1_000)
    one_call = estimate_reservation_usd(body, [_deployment()])
    retries_and_hedge = estimate_reservation_usd(body, [_deployment()], attempt_bound=4)
    assert one_call > 0
    assert retries_and_hedge == pytest.approx(one_call * 4)
    assert estimate_reservation_usd(body, [_deployment()], attempt_bound=0) == one_call


async def test_unbudgeted_reservation_releases_the_read_transaction(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-none")
        session.add(tenant)
        await session.commit()
        # Simulate the engine's authentication read before reservation.
        await session.execute(select(Tenant).where(Tenant.id == tenant.id))
        assert session.in_transaction()
        reservation = await reserve_budget(session, _auth(tenant, daily=None), _body(), [_deployment()])
        assert reservation.amount_usd == 0
        assert not session.in_transaction(), "connection must return to the pool before upstream I/O"


async def test_concurrent_reservations_cannot_both_overspend(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-atomic")
        session.add(tenant)
        await session.commit()
        tenant_id = tenant.id

    async def reserve_one():
        async with get_session_factory()() as session:
            fresh = await session.get(Tenant, tenant_id)
            assert fresh is not None
            return await reserve_budget(session, _auth(fresh), _body(), [_deployment()])

    results = await asyncio.gather(reserve_one(), reserve_one(), return_exceptions=True)
    successes = [item for item in results if not isinstance(item, BaseException)]
    failures = [item for item in results if isinstance(item, BudgetExceeded)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    async with get_session_factory()() as session:
        holds = (await session.execute(BudgetHold.__table__.select())).all()
        assert len(holds) == 1


async def test_concurrent_feature_reservations_cannot_both_overspend(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-feature-atomic", daily_budget_usd=100.0)
        session.add(tenant)
        await session.flush()
        session.add(
            FeatureBudget(
                tenant_id=tenant.id,
                feature="checkout",
                daily_budget_usd=1.5,
            )
        )
        await session.commit()
        tenant_id = tenant.id

    async def reserve_one():
        async with get_session_factory()() as session:
            fresh = await session.get(Tenant, tenant_id)
            assert fresh is not None
            return await reserve_budget(
                session,
                _auth(fresh, daily=100.0),
                _body(feature="checkout"),
                [_deployment()],
            )

    results = await asyncio.gather(reserve_one(), reserve_one(), return_exceptions=True)
    successes = [item for item in results if not isinstance(item, BaseException)]
    failures = [item for item in results if isinstance(item, BudgetExceeded)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    assert failures[0].details["scope"] == "feature_day"
    async with get_session_factory()() as session:
        holds = (await session.execute(select(BudgetHold))).scalars().all()
    assert {hold.scope for hold in holds} == {"tenant", "feature"}


async def test_feature_holds_do_not_count_against_another_feature(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-feature-isolation", daily_budget_usd=100.0)
        session.add(tenant)
        await session.flush()
        for feature in ("checkout", "search"):
            session.add(
                FeatureBudget(
                    tenant_id=tenant.id,
                    feature=feature,
                    daily_budget_usd=1.5,
                )
            )
        await session.commit()
        tenant_id = tenant.id

    async def reserve_one(feature: str):
        async with get_session_factory()() as session:
            fresh = await session.get(Tenant, tenant_id)
            assert fresh is not None
            reservation = await reserve_budget(
                session,
                _auth(fresh, daily=100.0),
                _body(feature=feature),
                [_deployment()],
            )
            await session.commit()
            return reservation

    checkout, search = await asyncio.gather(
        reserve_one("checkout"),
        reserve_one("search"),
    )
    assert checkout.amount_usd > 0
    assert search.amount_usd > 0
    async with get_session_factory()() as session:
        holds = (await session.execute(select(BudgetHold))).scalars().all()
    assert {(hold.scope, hold.feature) for hold in holds} == {
        ("tenant", None),
        ("feature", "checkout"),
        ("feature", "search"),
    }


async def test_spend_is_read_from_postgres_after_redis_flush(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-durable")
        session.add(tenant)
        await session.flush()
        session.add(
            RequestRecord(
                tenant_id=tenant.id,
                public_model="budget-test",
                status="success",
                started_at=utcnow(),
                cost_usd=1.4,
                cost_source="gateway_estimate",
            )
        )
        await session.commit()
        tenant_id = tenant.id

    await get_store().client.flushdb()
    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        with pytest.raises(BudgetExceeded) as exc_info:
            await reserve_budget(session, _auth(fresh, daily=1.4), _body(max_tokens=1), [_deployment()])
    assert exc_info.value.details["spent_usd"] == 1.4


async def test_hedge_cost_consumes_budget(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-hedge")
        session.add(tenant)
        await session.flush()
        session.add(
            RequestRecord(
                tenant_id=tenant.id,
                public_model="budget-test",
                status="success",
                started_at=utcnow(),
                cost_usd=0.8,
                cost_source="gateway_estimate",
                hedge_cost_usd=0.6,
                hedge_cost_source="gateway_estimate",
            )
        )
        await session.commit()
        tenant_id = tenant.id

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        with pytest.raises(BudgetExceeded) as exc_info:
            await reserve_budget(session, _auth(fresh, daily=1.4), _body(max_tokens=1), [_deployment()])
    assert exc_info.value.details["spent_usd"] == 1.4


async def test_cache_hit_cost_does_not_consume_budget(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-cache-hit")
        session.add(tenant)
        await session.flush()
        session.add(
            RequestRecord(
                tenant_id=tenant.id,
                public_model="budget-test",
                status="success",
                started_at=utcnow(),
                cost_usd=1.4,
                cost_source="gateway_estimate",
                cache_hit=True,
            )
        )
        await session.commit()
        tenant_id = tenant.id

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        hold = await reserve_budget(session, _auth(fresh, daily=1.5), _body(max_tokens=1), [_deployment()])
    assert hold.ids


async def test_released_hold_no_longer_reserves_budget(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-release")
        session.add(tenant)
        await session.commit()
        fresh = await session.get(Tenant, tenant.id)
        assert fresh is not None
        hold = await reserve_budget(session, _auth(fresh), _body(), [_deployment()])
        assert hold.ids
        await release_budget(session, hold)
        await session.commit()
    async with get_session_factory()() as session:
        remaining = (await session.execute(BudgetHold.__table__.select())).all()
        assert remaining == []


async def _hold_expiry(hold_id: str) -> datetime:
    async with get_session_factory()() as session:
        value = (
            await session.execute(select(BudgetHold.expires_at).where(BudgetHold.id == hold_id))
        ).scalar_one()
    # SQLite returns naive values even with DateTime(timezone=True).
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _set_hold_expiry(hold_id: str, expires_at: datetime) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(BudgetHold).where(BudgetHold.id == hold_id).values(expires_at=expires_at)
        )
        await session.commit()


async def test_active_hold_renews_and_keeps_reserving(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-renew")
        session.add(tenant)
        await session.commit()
        tenant_id = tenant.id

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        hold = await reserve_budget(session, _auth(fresh), _body(max_tokens=1_000), [_deployment()])
    assert len(hold.ids) == 1
    before = await _hold_expiry(hold.ids[0])

    assert await renew_budget(hold) is True
    after = await _hold_expiry(hold.ids[0])
    assert after > before

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        with pytest.raises(BudgetExceeded):
            await reserve_budget(session, _auth(fresh), _body(max_tokens=1_000), [_deployment()])
    await release_budget_durably(hold)


async def test_expired_hold_is_not_resurrected(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-expired-renew")
        session.add(tenant)
        await session.commit()
        tenant_id = tenant.id

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        hold = await reserve_budget(session, _auth(fresh), _body(max_tokens=1_000), [_deployment()])
    assert hold.ids
    await _set_hold_expiry(hold.ids[0], utcnow() - timedelta(seconds=1))

    assert await renew_budget(hold) is False
    assert await _hold_expiry(hold.ids[0]) < utcnow()

    # Admission is allowed to treat the expired row as free capacity again.
    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        replacement = await reserve_budget(session, _auth(fresh), _body(max_tokens=1_000), [_deployment()])
    assert replacement.ids
    await release_budget_durably(hold)
    await release_budget_durably(replacement)


async def test_heartbeat_loop_extends_a_live_hold(client) -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="budget-loop")
        session.add(tenant)
        await session.commit()
        tenant_id = tenant.id

    async with get_session_factory()() as session:
        fresh = await session.get(Tenant, tenant_id)
        assert fresh is not None
        hold = await reserve_budget(session, _auth(fresh), _body(max_tokens=1_000), [_deployment()])
    assert hold.ids
    await _set_hold_expiry(hold.ids[0], utcnow() + timedelta(seconds=1.2))
    task = asyncio.create_task(_heartbeat_loop(hold, 1))
    try:
        await asyncio.sleep(1.5)
        assert await _hold_expiry(hold.ids[0]) > utcnow() + timedelta(seconds=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await release_budget_durably(hold)
