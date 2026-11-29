"""Provider configuration loading and deterministic deployment ordering."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import NoCompatibleProvider, NoRouteForModel
from app.models import Provider
from app.providers.base import Deployment

CACHE_TTL_SECONDS = 5.0


@dataclass(slots=True)
class _CacheEntry:
    deployments: list[Deployment]
    loaded_at: float


_cache: _CacheEntry | None = None


def invalidate_provider_cache() -> None:
    global _cache
    _cache = None


async def load_deployments(session: AsyncSession, *, force: bool = False) -> list[Deployment]:
    global _cache
    now = time.monotonic()
    if not force and _cache is not None and (now - _cache.loaded_at) < CACHE_TTL_SECONDS:
        return _cache.deployments
    stmt = select(Provider).where(Provider.enabled.is_(True)).order_by(Provider.priority, Provider.name)
    rows = (await session.execute(stmt)).scalars().all()
    deployments = [Deployment.from_row(row) for row in rows]
    _cache = _CacheEntry(deployments=deployments, loaded_at=now)
    return deployments


def available_public_models(deployments: list[Deployment]) -> list[str]:
    return sorted({deployment.public_model for deployment in deployments})


def select_candidates(
    deployments: list[Deployment],
    requested_model: str | None,
    *,
    require_tools: bool = False,
    require_streaming: bool = False,
) -> list[Deployment]:
    """Resolve a request into an ordered candidate list.

    Resolution order: explicit public model alias, provider name, or the configured default alias.
    Providers that cannot satisfy a required capability are excluded before ordering.
    """
    if not deployments:
        raise NoRouteForModel(requested_model or "default", [])
    model = (requested_model or "").strip()
    settings = get_settings()
    if model in ("", "auto", "default"):
        model = settings.default_public_model
    group = [d for d in deployments if d.public_model == model]
    if not group:
        group = [d for d in deployments if d.name == model]
    if not group:
        raise NoRouteForModel(model, available_public_models(deployments))
    compatible = [
        d
        for d in group
        if (not require_tools or d.supports_tools) and (not require_streaming or d.supports_streaming)
    ]
    if not compatible:
        raise NoCompatibleProvider(model, requires_tools=require_tools, requires_streaming=require_streaming)
    return _order(compatible)


def _order(group: list[Deployment], *, rng: random.Random | None = None) -> list[Deployment]:
    """Order by priority; within a priority band pick by weight using a request-local RNG."""
    ordered = sorted(group, key=lambda d: (d.priority, d.name))
    result: list[Deployment] = []
    index = 0
    generator = rng or random.Random(  # noqa: S311 - weighted routing does not need crypto randomness
        time.time_ns()
    )
    while index < len(ordered):
        priority = ordered[index].priority
        band = [d for d in ordered if d.priority == priority]
        while band:
            weights = [max(0.0, deployment.weight) for deployment in band]
            if sum(weights) <= 0:
                weights = [1.0] * len(band)
            total = sum(weights)
            pick = generator.uniform(0, total)
            running = 0.0
            chosen = band[-1]
            for deployment, weight in zip(band, weights, strict=True):
                if weight <= 0:
                    continue
                running += weight
                if pick <= running:
                    chosen = deployment
                    break
            result.append(chosen)
            band = [d for d in band if d is not chosen]
        index += len([d for d in ordered if d.priority == priority])
    return result
