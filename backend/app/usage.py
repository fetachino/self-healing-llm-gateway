"""Token accounting and cost estimation.

Provider-reported cost is carried through untouched under ``provider_reported``.
Anything computed from configured prices is ``gateway_estimate`` and must never be
presented to a user as billing data. Every cost carries a pricing version so a
stored amount can be reproduced after a provider changes its price list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from app.providers.base import Deployment, Usage

CostSource = Literal["provider_reported", "gateway_estimate", "unavailable"]
PRICING_VERSION = "2026-12-01"


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    usd: float
    source: CostSource
    pricing_version: str | None = None
    gateway_estimated_usd: float = 0.0

    @property
    def estimated(self) -> bool:
        return self.source != "provider_reported"

    def to_dict(self) -> dict[str, Any]:
        note = {
            "provider_reported": "Provider-reported cost; not independently verified by the gateway.",
            "gateway_estimate": (
                "Estimated from configured list prices and gateway usage; not a provider invoice."
            ),
            "unavailable": "Cost unavailable: no provider cost and no configured price.",
        }[self.source]
        return {
            "usd": round(self.usd, 8),
            "source": self.source,
            "pricing_version": self.pricing_version,
            "estimated": self.estimated,
            "gateway_estimated_usd": round(self.gateway_estimated_usd, 8),
            "note": note,
        }


def calculate_gateway_cost(deployment: Deployment, usage: Usage) -> float:
    """Price the call from the deployment configured list prices.

    Cached input tokens are a subset of prompt tokens in provider usage. They
    are deliberately priced at the full input rate because the gateway does not
    know each provider's cache discount; this is a conservative upper bound,
    not an invented discount. The max() tolerates providers that report only a
    cached-read count without a prompt total.
    """
    if deployment.input_price_per_mtok <= 0 and deployment.output_price_per_mtok <= 0:
        return 0.0
    billable_input = max(0, usage.input_tokens, usage.cached_input_tokens)
    usd = (
        billable_input / 1_000_000 * deployment.input_price_per_mtok
        + max(0, usage.output_tokens) / 1_000_000 * deployment.output_price_per_mtok
    )
    return max(0.0, usd)


def estimate_cost(deployment: Deployment, usage: Usage) -> CostBreakdown:
    gateway = calculate_gateway_cost(deployment, usage)
    if usage.provider_cost_usd is not None:
        return CostBreakdown(
            usd=max(0.0, float(usage.provider_cost_usd)),
            source="provider_reported",
            pricing_version=None,
            gateway_estimated_usd=gateway,
        )
    if deployment.input_price_per_mtok <= 0 and deployment.output_price_per_mtok <= 0:
        return CostBreakdown(
            usd=0.0,
            source="unavailable",
            pricing_version=None,
            gateway_estimated_usd=0.0,
        )
    return CostBreakdown(
        usd=gateway,
        source="gateway_estimate",
        pricing_version=PRICING_VERSION,
        gateway_estimated_usd=gateway,
    )


def usage_to_dict(usage: Usage) -> dict[str, Any]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
        "estimated": usage.estimated,
        "provider_cost_usd": usage.provider_cost_usd,
    }


def usage_from_dict(data: dict[str, Any]) -> Usage:
    return Usage(
        input_tokens=int(data.get("input_tokens", 0) or 0),
        output_tokens=int(data.get("output_tokens", 0) or 0),
        total_tokens=int(data.get("total_tokens", 0) or 0),
        estimated=bool(data.get("estimated", True)),
        provider_cost_usd=data.get("provider_cost_usd"),
        cached_input_tokens=int(data.get("cached_input_tokens", 0) or 0),
    )
