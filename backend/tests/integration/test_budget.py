from __future__ import annotations

from app.db import get_session_factory
from app.models import Tenant
from sqlalchemy import update

from tests.conftest import AUTH_HEADERS


async def test_exhausted_budget_blocks_requests(client) -> None:
    async with get_session_factory()() as session:
        await session.execute(update(Tenant).values(daily_budget_usd=0.0))
        await session.commit()
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "smart-chat", "messages": [{"role": "user", "content": "budget"}]},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_exceeded"
    assert response.json()["error"]["details"]["scope"] == "daily"
