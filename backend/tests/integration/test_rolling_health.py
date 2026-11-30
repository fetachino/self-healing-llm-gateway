"""Rolling provider health: percentiles, expiry, boundedness, concurrency and multi-worker reads."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from app.redis_state import StateStore, get_store


async def _record(store: StateStore, provider: str, latency: float, ok: bool = True, **kwargs: Any) -> None:
    await store.record_health(
        provider,
        ok=ok,
        latency_ms=latency,
        error_class=None if ok else "server_error",
        **kwargs,
    )


async def test_percentiles_are_exact_linear_interpolation(client) -> None:
    store = get_store()
    for latency in range(1, 101):
        await _record(store, "pct", float(latency))
    snapshot = await store.health_snapshot("pct", window_seconds=300, max_samples=512)
    assert snapshot["sample_count"] == 100
    assert snapshot["p50_ms"] == pytest.approx(50.5, abs=0.01)
    assert snapshot["p95_ms"] == pytest.approx(95.05, abs=0.01)
    assert snapshot["p99_ms"] == pytest.approx(99.01, abs=0.01)
    assert snapshot["success_rate"] == 1.0


async def test_rolling_window_is_bounded_and_keeps_newest_samples(client) -> None:
    store = get_store()
    for index in range(20):
        await _record(store, "bounded", float(index), ok=index % 2 == 0, max_samples=10)
    raw = await store.client.lrange("shg:health:samples:bounded", 0, -1)
    assert len(raw) == 10
    snapshot = await store.health_snapshot("bounded", window_seconds=300, max_samples=10)
    assert snapshot["sample_count"] == 10
    assert snapshot["successes"] == 5
    # The oldest retained observation is index 10 (even) and newest is 19 (odd).
    assert snapshot["last_success_at"] is not None
    assert snapshot["last_failure_at"] is not None


async def test_old_samples_expire_from_the_window(client) -> None:
    store = get_store()
    key = "shg:health:samples:expiry"
    now = time.time()
    old = {"ts": int((now - 120) * 1000), "ok": False, "latency_ms": 9000, "error_class": "timeout"}
    fresh = {"ts": int(now * 1000), "ok": True, "latency_ms": 20, "error_class": None}
    await store.client.rpush(key, json.dumps(old), json.dumps(fresh))
    snapshot = await store.health_snapshot("expiry", window_seconds=60, max_samples=512)
    assert snapshot["sample_count"] == 1
    assert snapshot["failures"] == 0
    assert snapshot["p95_ms"] == pytest.approx(20.0)


async def test_sample_key_has_expiry_and_insufficient_samples_are_flagged(client, monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "health_min_samples", 5)
    store = get_store()
    for index in range(4):
        await _record(store, "min-gate", float(index))
    snapshot = await store.health_snapshot("min-gate", window_seconds=300, max_samples=512)
    assert snapshot["sample_count"] == 4
    assert snapshot["sufficient_samples"] is False
    await _record(store, "min-gate", 4.0)
    snapshot = await store.health_snapshot("min-gate", window_seconds=300, max_samples=512)
    assert snapshot["sufficient_samples"] is True
    ttl = await store.client.ttl("shg:health:samples:min-gate")
    assert ttl > 60


async def test_concurrent_writers_do_not_lose_samples(client) -> None:
    store = get_store()
    await asyncio.gather(
        *[_record(store, "concurrent", float(index), max_samples=512) for index in range(80)]
    )
    snapshot = await store.health_snapshot("concurrent", window_seconds=300, max_samples=512)
    raw = await store.client.llen("shg:health:samples:concurrent")
    assert snapshot["sample_count"] == 80
    assert raw == 80


async def test_second_worker_observes_the_same_rolling_window(client) -> None:
    first = get_store()
    second = StateStore.from_settings()
    try:
        for latency in (10.0, 20.0, 30.0, 40.0):
            await _record(first, "multi-worker", latency)
        snapshot = await second.health_snapshot("multi-worker", window_seconds=300, max_samples=512)
        assert snapshot["sample_count"] == 4
        assert snapshot["p50_ms"] == pytest.approx(25.0)
    finally:
        await second.close()


async def test_record_health_returns_cheap_window_stats(client) -> None:
    store = get_store()
    last: dict[str, Any] | None = None
    for index in range(20):
        last = await store.record_health(
            "cheap-stats",
            ok=index % 4 != 0,
            latency_ms=float(index + 1),
            error_class=None if index % 4 != 0 else "server_error",
            max_samples=10,
        )
    assert last is not None
    snapshot = await store.health_snapshot("cheap-stats", window_seconds=300, max_samples=10)
    assert last["sample_count"] == snapshot["sample_count"] == 10
    assert last["failures"] == snapshot["failures"]
    assert last["error_rate"] == pytest.approx(snapshot["error_rate"])
    assert last["p95_ms"] == pytest.approx(snapshot["p95_ms"], abs=0.001)


async def test_redis_failure_fails_open_without_raising(client) -> None:
    class BrokenScript:
        async def __call__(self, **kwargs: Any) -> Any:
            raise RuntimeError("redis unavailable")

    class BrokenClient:
        def register_script(self, script: str) -> BrokenScript:
            return BrokenScript()

    store = StateStore(BrokenClient())  # type: ignore[arg-type]
    assert await store.record_health("broken", ok=True, latency_ms=1.0, error_class=None) is None


async def test_error_classes_are_normalized_and_counted(client) -> None:
    store = get_store()
    await _record(store, "classes", 10.0, ok=False)
    await store.record_health("classes", ok=False, latency_ms=20.0, error_class="timeout")
    await store.record_health("classes", ok=False, latency_ms=30.0, error_class="rate_limit")
    await _record(store, "classes", 40.0)
    snapshot = await store.health_snapshot("classes", window_seconds=300, max_samples=512)
    assert snapshot["error_classes"] == {"rate_limit": 1, "server_error": 1, "timeout": 1}
    assert snapshot["timeouts"] == 1
    assert snapshot["rate_limits"] == 1
    assert snapshot["error_rate"] == pytest.approx(0.75)
    assert snapshot["consecutive_failures"] == 0
