from __future__ import annotations

import asyncio

import pytest
from app.budget import release_budget, reserve_budget
from app.db import get_session_factory
from app.errors import BudgetExceeded
from app.models import BudgetHold, RequestRecord, Tenant, utcnow
from app.providers.base import Deployment
from app.redis_state import get_store
from app.schemas import ChatCompletionRequest
from app.security import AuthContext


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


def _body(max_tokens: int = 1_000) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="budget-test",
        messages=[{"role": "user", "content": "reserve a lot"}],
        max_tokens=max_tokens,
    )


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
