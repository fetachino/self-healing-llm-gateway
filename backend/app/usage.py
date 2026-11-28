"""Token accounting and cost estimation.

Provider-reported cost is carried through untouched under ``provider_reported``.
Anything computed from configured prices is ``gateway_estimate`` and must never be
presented to a user as billing data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from app.providers.base import Deployment, Usage

CostSource = Literal["provider_reported", "gateway_estimate", "unavailable"]


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    usd: float
    source: CostSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "usd": round(self.usd, 8),
            "source": self.source,
            "note": "Estimated cost, not a provider invoice.",
        }


def estimate_cost(deployment: Deployment, usage: Usage) -> CostBreakdown:
    if usage.provider_cost_usd is not None:
        return CostBreakdown(usd=max(0.0, float(usage.provider_cost_usd)), source="provider_reported")
    if deployment.input_price_per_mtok <= 0 and deployment.output_price_per_mtok <= 0:
        return CostBreakdown(usd=0.0, source="unavailable")
    usd = (
        usage.input_tokens / 1_000_000 * deployment.input_price_per_mtok
        + usage.output_tokens / 1_000_000 * deployment.output_price_per_mtok
    )
    return CostBreakdown(usd=max(0.0, usd), source="gateway_estimate")


def usage_to_dict(usage: Usage) -> dict[str, Any]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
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
    )
