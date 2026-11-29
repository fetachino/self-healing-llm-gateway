from __future__ import annotations

import asyncio

from app.db import get_session_factory
from app.models import BudgetHold, Provider, RequestRecord, Tenant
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
