"""Metric accounting checks that do not need a live HTTP request."""

from types import SimpleNamespace

from app.metrics import ESTIMATED_COST
from app.routing.engine import Router


def _observation(provider: str, cost: float) -> SimpleNamespace:
    return SimpleNamespace(
        provider=provider,
        served_model=f"model-{provider}",
        latency_ms=1.0,
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        cost=SimpleNamespace(usd=cost),
        hedge=None,
    )


def test_cache_hits_are_savings_not_spend() -> None:
    engine = object.__new__(Router)
    auth = SimpleNamespace(tenant_name="metrics-unit-test")
    labels = {"provider": "cache", "model": "model-cache", "tenant": "metrics-unit-test"}
    before = ESTIMATED_COST.labels(**labels)._value.get()  # type: ignore[attr-defined]

    engine._observe(_observation("cache", 0.25), auth, streamed=False)

    after = ESTIMATED_COST.labels(**labels)._value.get()  # type: ignore[attr-defined]
    assert after == before


def test_provider_cost_is_recorded() -> None:
    engine = object.__new__(Router)
    auth = SimpleNamespace(tenant_name="metrics-unit-test")
    labels = {"provider": "mock-test", "model": "model-mock-test", "tenant": "metrics-unit-test"}
    before = ESTIMATED_COST.labels(**labels)._value.get()  # type: ignore[attr-defined]

    engine._observe(_observation("mock-test", 0.25), auth, streamed=False)

    after = ESTIMATED_COST.labels(**labels)._value.get()  # type: ignore[attr-defined]
    assert after == before + 0.25
