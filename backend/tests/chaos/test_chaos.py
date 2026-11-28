"""Fault-injection control plane and effect tests."""

from __future__ import annotations

import pytest
from app.chaos import ChaosManager
from app.errors import GatewayError

from tests.conftest import AUTH_HEADERS, CHAOS_HEADERS


async def test_chaos_inject_draw_apply_and_clear(client) -> None:
    manager = ChaosManager()
    await manager.inject("mock-primary", mode="server_error", rate=1.0, duration_seconds=30)
    effect = await manager.draw("mock-primary")
    assert effect is not None
    assert effect.mode == "server_error"
    with pytest.raises(GatewayError) as caught:
        await manager.apply("mock-primary", effect)
    assert caught.value.details["chaos"] is True
    assert caught.value.retryable is True
    await manager.clear("mock-primary")
    assert await manager.draw("mock-primary") is None


async def test_zero_rate_fault_never_fires(client) -> None:
    manager = ChaosManager()
    await manager.inject("mock-primary", mode="timeout", rate=0.0, duration_seconds=30)
    for _ in range(5):
        assert await manager.draw("mock-primary") is None


async def test_chaos_control_plane_lists_and_deletes(client) -> None:
    injected = await client.post(
        "/internal/chaos",
        json={"provider": "mock-secondary", "mode": "slow", "latency_ms": 10, "duration_seconds": 30},
        headers=CHAOS_HEADERS,
    )
    assert injected.status_code == 200
    listing = await client.get("/internal/chaos", headers=CHAOS_HEADERS)
    assert listing.status_code == 200
    assert "mock-secondary" in listing.json()["active"]
    deleted = await client.delete("/internal/chaos/mock-secondary", headers=CHAOS_HEADERS)
    assert deleted.status_code == 200
    listing = await client.get("/internal/chaos", headers=CHAOS_HEADERS)
    assert "mock-secondary" not in listing.json()["active"]


async def test_fault_reaches_gateway_requests(client) -> None:
    await client.post(
        "/internal/chaos",
        json={"provider": "mock-fast", "mode": "server_error", "rate": 1.0, "duration_seconds": 30},
        headers=CHAOS_HEADERS,
    )
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "fast-chat", "messages": [{"role": "user", "content": "chaos"}]},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 500
    assert response.json()["error"]["class"] == "server_error"
