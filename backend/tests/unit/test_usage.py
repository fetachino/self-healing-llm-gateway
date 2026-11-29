from __future__ import annotations

from app.providers.base import Deployment, Usage
from app.usage import PRICING_VERSION, calculate_gateway_cost, estimate_cost, usage_from_dict, usage_to_dict


def _deployment(input_price: float = 1.0, output_price: float = 2.0) -> Deployment:
    return Deployment(
        id="p",
        name="p",
        kind="mock",
        public_model="m",
        model="m-v1",
        litellm_model=None,
        api_base=None,
        api_key_env=None,
        priority=1,
        weight=1.0,
        timeout_seconds=30.0,
        input_price_per_mtok=input_price,
        output_price_per_mtok=output_price,
        context_window=1000,
        supports_streaming=True,
        supports_tools=False,
    )


def test_cache_read_tokens_are_not_double_counted() -> None:
    usage = Usage(
        input_tokens=1_000_000, output_tokens=0, total_tokens=1_000_000, cached_input_tokens=900_000
    )
    assert calculate_gateway_cost(_deployment(), usage) == 1.0


def test_cached_only_reporting_is_priced_as_input() -> None:
    usage = Usage(input_tokens=0, output_tokens=0, total_tokens=0, cached_input_tokens=500_000)
    assert calculate_gateway_cost(_deployment(), usage) == 0.5


def test_provider_reported_cost_is_preserved_and_estimate_is_exposed() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        total_tokens=2_000_000,
        provider_cost_usd=0.75,
    )
    cost = estimate_cost(_deployment(), usage)
    assert cost.source == "provider_reported"
    assert cost.usd == 0.75
    assert cost.gateway_estimated_usd == 3.0
    assert cost.pricing_version is None
    assert cost.estimated is False
    assert cost.to_dict()["note"].startswith("Provider-reported cost")


def test_gateway_cost_carries_pricing_version() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=0, total_tokens=1_000_000)
    cost = estimate_cost(_deployment(), usage)
    assert cost.source == "gateway_estimate"
    assert cost.pricing_version == PRICING_VERSION
    assert cost.to_dict()["estimated"] is True
    assert cost.to_dict()["note"].startswith("Estimated from configured list prices")


def test_unpriced_deployment_is_unavailable_not_zero_priced() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000, total_tokens=2_000_000)
    cost = estimate_cost(_deployment(0.0, 0.0), usage)
    assert cost.source == "unavailable"
    assert cost.pricing_version is None


def test_usage_roundtrip_keeps_cached_tokens() -> None:
    usage = Usage(
        input_tokens=10,
        output_tokens=4,
        total_tokens=14,
        estimated=False,
        provider_cost_usd=0.01,
        cached_input_tokens=6,
    )
    restored = usage_from_dict(usage_to_dict(usage))
    assert restored == usage
