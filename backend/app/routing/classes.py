"""Server-owned request-class preferences and validated class-aware ordering."""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import GatewayError, InvalidRequestError
from app.models import RequestClass
from app.providers.base import Deployment

log = logging.getLogger(__name__)

DEFAULT_CLASS = "default"
CACHE_TTL_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class ClassPreference:
    provider: str
    priority: int | None = None
    weight: float | None = None


@dataclass(frozen=True, slots=True)
class RoutingClassPolicy:
    name: str
    description: str
    preferences: tuple[ClassPreference, ...]
    max_attempts: int | None = None
    hedge_enabled: bool = False
    hedge_delay_ms: int = 250


@dataclass(slots=True)
class _ClassCacheEntry:
    policies: dict[str, RoutingClassPolicy]
    loaded_at: float


_class_cache: _ClassCacheEntry | None = None


def invalidate_class_cache() -> None:
    global _class_cache
    _class_cache = None


def parse_preferences(raw: object) -> tuple[ClassPreference, ...]:
    if raw in (None, ""):
        return ()
    if not isinstance(raw, list):
        raise ValueError("preferences must be a list")
    parsed: list[ClassPreference] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"preference {index} must be an object")
        allowed = {"provider", "priority", "weight"}
        unknown = set(item) - allowed
        if unknown:
            raise ValueError(f"preference {index} has unknown keys: {sorted(unknown)}")
        provider = item.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError(f"preference {index} requires a provider name")
        if provider in seen:
            raise ValueError(f"provider {provider!r} is listed more than once")
        seen.add(provider)
        priority = item.get("priority")
        if priority is not None and (
            not isinstance(priority, int) or isinstance(priority, bool) or priority < 0
        ):
            raise ValueError(f"preference {index} priority must be a non-negative integer")
        weight = item.get("weight")
        if weight is not None:
            if not isinstance(weight, int | float) or isinstance(weight, bool) or weight <= 0:
                raise ValueError(f"preference {index} weight must be positive")
            weight = float(weight)
        parsed.append(ClassPreference(provider=provider, priority=priority, weight=weight))
    return tuple(parsed)


async def load_request_classes(
    session: AsyncSession, *, force: bool = False
) -> dict[str, RoutingClassPolicy]:
    global _class_cache
    now = time.monotonic()
    if not force and _class_cache is not None and (now - _class_cache.loaded_at) < CACHE_TTL_SECONDS:
        return _class_cache.policies
    rows = (await session.execute(select(RequestClass).where(RequestClass.enabled.is_(True)))).scalars().all()
    policies: dict[str, RoutingClassPolicy] = {}
    for row in rows:
        try:
            preferences = parse_preferences(row.preferences)
        except ValueError as exc:
            log.error(
                "invalid request-class configuration",
                extra={"extra_fields": {"class": row.name, "error": str(exc)}},
            )
            continue
        policies[row.name] = RoutingClassPolicy(
            name=row.name,
            description=row.description,
            preferences=preferences,
            max_attempts=row.max_attempts,
            hedge_enabled=bool(row.hedge_enabled),
            hedge_delay_ms=row.hedge_delay_ms,
        )
    _class_cache = _ClassCacheEntry(policies=policies, loaded_at=now)
    return policies


def resolve_class(name: str | None, policies: dict[str, RoutingClassPolicy]) -> RoutingClassPolicy:
    normalized = (name or DEFAULT_CLASS).strip().lower()
    if not normalized:
        normalized = DEFAULT_CLASS
    if normalized == DEFAULT_CLASS:
        return policies.get(DEFAULT_CLASS) or RoutingClassPolicy(DEFAULT_CLASS, "Default routing", ())
    policy = policies.get(normalized)
    if policy is None:
        raise InvalidRequestError(
            f"Unknown request_class {normalized!r}; choose a configured class",
            code="unknown_request_class",
        )
    return policy


def _validate_policy_providers(policy: RoutingClassPolicy, deployments: list[Deployment]) -> None:
    known = {deployment.name for deployment in deployments}
    missing = [pref.provider for pref in policy.preferences if pref.provider not in known]
    if missing:
        # A stale preference is a server configuration error, not a reason to
        # silently route somewhere the operator did not select.
        raise GatewayError(
            f"Request class {policy.name!r} references unavailable providers: {', '.join(missing)}",
            code="request_class_misconfigured",
            status_code=503,
            details={"request_class": policy.name},
        )


def order_for_class(
    deployments: list[Deployment],
    policy: RoutingClassPolicy,
    *,
    rng: random.Random | None = None,
    known: list[Deployment] | None = None,
) -> list[Deployment]:
    """Apply the class preference list to already capability-filtered deployments.

    Listed providers receive their configured priority (list order by default)
    and weight. Unlisted compatible providers remain ordered after them as
    failover candidates, so an unavailable preferred provider still fails over.
    """
    if not policy.preferences:
        return order_deployments(deployments, rng=rng)
    # Validate names against every enabled deployment, not just the
    # capability/model-filtered candidates: a preferred provider that cannot
    # serve this request is skipped for failover, while a provider deleted from
    # configuration remains a hard configuration error.
    _validate_policy_providers(policy, known if known is not None else deployments)
    by_name = {deployment.name: deployment for deployment in deployments}
    ordered: list[Deployment] = []
    used: set[str] = set()
    for index, preference in enumerate(policy.preferences):
        deployment = by_name.get(preference.provider)
        if deployment is None:
            continue
        priority = preference.priority if preference.priority is not None else index * 10
        weight = preference.weight if preference.weight is not None else deployment.weight
        ordered.append(replace(deployment, priority=priority, weight=weight))
        used.add(deployment.name)
    offset = (len(policy.preferences) + 1) * 100
    for deployment in deployments:
        if deployment.name in used:
            continue
        ordered.append(replace(deployment, priority=offset + deployment.priority))
    return order_deployments(ordered, rng=rng)


def order_deployments(group: list[Deployment], *, rng: random.Random | None = None) -> list[Deployment]:
    """Order by priority; within a priority band pick by weight."""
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


def selection_reason(chosen: Deployment, ordered: list[Deployment], policy: RoutingClassPolicy) -> str:
    rank = next((index + 1 for index, item in enumerate(ordered) if item.name == chosen.name), None)
    if policy.preferences:
        preference = next(
            (index + 1 for index, item in enumerate(policy.preferences) if item.provider == chosen.name),
            None,
        )
        position = f"preference={preference}/{len(policy.preferences)}" if preference else "base-fallback"
        return f"class={policy.name}; selected={chosen.name}; {position}; candidate_rank={rank}"
    return (
        f"class={policy.name}; selected={chosen.name}; "
        f"base-priority={chosen.priority}; candidate_rank={rank}"
    )
