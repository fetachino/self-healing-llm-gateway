from __future__ import annotations

from app.routing.breaker import BreakerSnapshot
from app.routing.health import evaluate


def snapshot(state: str = "closed", failures: int = 0) -> BreakerSnapshot:
    return BreakerSnapshot(
        provider="mock-primary",
        state=state,
        failures_in_window=failures,
        cooldown_ms=0,
        cooldown_remaining_ms=0,
        escalations=0,
        probes=0,
    )


def test_healthy_when_no_failures() -> None:
    health = evaluate("mock-primary", {"successes": 10, "failures": 0, "consecutive_failures": 0}, snapshot())
    assert health.status == "healthy"
    assert health.to_dict()["status"] == "healthy"


def test_degraded_with_recent_failures() -> None:
    health = evaluate(
        "mock-primary", {"successes": 10, "failures": 4, "consecutive_failures": 2}, snapshot(failures=4)
    )
    assert health.status in ("degraded", "unhealthy")


def test_open_breaker_is_unhealthy() -> None:
    health = evaluate(
        "mock-primary", {"successes": 1, "failures": 5, "consecutive_failures": 5}, snapshot("open", 5)
    )
    assert health.status == "unhealthy"


def test_half_open_is_recovering() -> None:
    health = evaluate(
        "mock-primary", {"successes": 1, "failures": 5, "consecutive_failures": 0}, snapshot("half_open")
    )
    assert health.status == "recovering"
