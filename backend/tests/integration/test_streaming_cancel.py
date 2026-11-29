from __future__ import annotations

import asyncio

import pytest
from app.db import get_session_factory
from app.models import BudgetHold, Provider, ProviderAttempt, RequestRecord, Tenant
from app.providers.base import StreamChunk, Usage
from app.routing.engine import ADAPTERS, Router
from app.routing.registry import invalidate_provider_cache
from app.routing.streaming import StreamingSession
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from sqlalchemy import func, select


class SlowProvider:
    kind = "slow-test"

    async def stream(self, deployment, request):
        yield StreamChunk(text="first")
        await asyncio.sleep(60)
        yield StreamChunk(finish_reason="stop", usage=Usage(input_tokens=3, output_tokens=1))


class BrokenStreamProvider:
    kind = "broken-stream-test"

    async def stream(self, deployment, request):
        yield StreamChunk(text="partial")
        raise RuntimeError("stream exploded after a chunk")


async def test_cancelling_a_stream_persists_and_releases_its_hold(client) -> None:
    ADAPTERS["slow-test"] = SlowProvider()
    async with get_session_factory()() as session:
        session.add(
            Provider(
                name="slow-test",
                kind="slow-test",
                public_model="slow-chat",
                model="slow-test-v1",
                priority=1,
                weight=1.0,
                context_window=32768,
                supports_tools=False,
                supports_streaming=True,
                enabled=True,
            )
        )
        tenant = (await session.execute(select(Tenant).limit(1))).scalar_one()
        await session.commit()
        auth = AuthContext(
            tenant_id=tenant.id,
            tenant_name=tenant.name,
            api_key_id="stream-key",
            rate_limit_rpm=tenant.rate_limit_rpm,
            daily_budget_usd=tenant.daily_budget_usd,
            monthly_budget_usd=tenant.monthly_budget_usd,
            cache_enabled=tenant.cache_enabled,
        )
    invalidate_provider_cache()
    body = ChatCompletionRequest(
        model="slow-chat",
        messages=[{"role": "user", "content": "cancel me"}],
        stream=True,
    )
    session_obj = StreamingSession(Router(), auth, body, request_id="req-cancel-1")
    await session_obj.preflight()
    events = session_obj.events()
    first = await anext(events)
    assert first[0] == "delta"
    await events.aclose()
    async with get_session_factory()() as session:
        record = await session.get(RequestRecord, "req-cancel-1")
        assert record is not None
        assert record.status == "cancelled"
        holds = (await session.execute(select(func.count()).select_from(BudgetHold))).scalar_one()
        assert holds == 0
        attempts = (
            (
                await session.execute(
                    select(ProviderAttempt).where(ProviderAttempt.request_id == "req-cancel-1")
                )
            )
            .scalars()
            .all()
        )
        assert len(attempts) == 1
        assert attempts[0].outcome == "cancelled"
        assert attempts[0].cost_source in {"gateway_estimate", "unavailable"}
        assert record.retry_cost_usd == 0.0


async def test_midstream_error_bills_the_partial_attempt_once(client) -> None:
    ADAPTERS["broken-stream-test"] = BrokenStreamProvider()
    async with get_session_factory()() as session:
        session.add(
            Provider(
                name="broken-stream-test",
                kind="broken-stream-test",
                public_model="broken-stream-chat",
                model="broken-stream-v1",
                priority=1,
                weight=1.0,
                context_window=32768,
                supports_tools=False,
                supports_streaming=True,
                enabled=True,
                input_price_per_mtok=1.0,
                output_price_per_mtok=2.0,
            )
        )
        tenant = (await session.execute(select(Tenant).limit(1))).scalar_one()
        await session.commit()
        auth = AuthContext(
            tenant_id=tenant.id,
            tenant_name=tenant.name,
            api_key_id="broken-stream-key",
            rate_limit_rpm=tenant.rate_limit_rpm,
            daily_budget_usd=tenant.daily_budget_usd,
            monthly_budget_usd=tenant.monthly_budget_usd,
            cache_enabled=tenant.cache_enabled,
        )
    invalidate_provider_cache()
    body = ChatCompletionRequest(
        model="broken-stream-chat",
        messages=[{"role": "user", "content": "break midstream"}],
        stream=True,
    )
    session_obj = StreamingSession(Router(), auth, body, request_id="req-broken-stream-1")
    await session_obj.preflight()
    saw_error = False
    async for event in session_obj.events():
        if event[0] == "error":
            saw_error = True
            break
    assert saw_error

    async with get_session_factory()() as session:
        record = await session.get(RequestRecord, "req-broken-stream-1")
        assert record is not None
        assert record.status == "error"
        attempts = (
            (
                await session.execute(
                    select(ProviderAttempt).where(ProviderAttempt.request_id == "req-broken-stream-1")
                )
            )
            .scalars()
            .all()
        )
        assert len(attempts) == 1
        assert attempts[0].outcome == "error"
        assert record.cost_usd == attempts[0].cost_usd
        assert record.retry_cost_usd == 0.0
        assert record.cost_usd + record.retry_cost_usd + record.hedge_cost_usd == pytest.approx(
            attempts[0].cost_usd
        )
