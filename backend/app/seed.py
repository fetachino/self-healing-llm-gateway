"""Idempotent demo seed: tenants, API key bootstrap and mock provider deployments."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, Provider, RequestClass, Tenant
from app.security import extract_key_prefix, hash_api_key

log = logging.getLogger(__name__)

DEMO_PROVIDERS = [
    {
        "name": "mock-primary",
        "kind": "mock",
        "public_model": "smart-chat",
        "model": "mock-primary-v1",
        "priority": 10,
        "weight": 1.0,
        "base_latency_ms": 90,
        "input_price_per_mtok": 0.15,
        "output_price_per_mtok": 0.60,
        "context_window": 32768,
        "supports_tools": True,
    },
    {
        "name": "mock-secondary",
        "kind": "mock",
        "public_model": "smart-chat",
        "model": "mock-secondary-v1",
        "priority": 20,
        "weight": 1.0,
        "base_latency_ms": 140,
        "input_price_per_mtok": 0.10,
        "output_price_per_mtok": 0.40,
        "context_window": 32768,
        "supports_tools": True,
    },
    {
        "name": "mock-tertiary",
        "kind": "mock",
        "public_model": "smart-chat",
        "model": "mock-tertiary-v1",
        "priority": 30,
        "weight": 1.0,
        "base_latency_ms": 210,
        "input_price_per_mtok": 0.05,
        "output_price_per_mtok": 0.20,
        "context_window": 16384,
        "supports_tools": False,
    },
    {
        "name": "mock-fast",
        "kind": "mock",
        "public_model": "fast-chat",
        "model": "mock-fast-v1",
        "priority": 10,
        "weight": 1.0,
        "base_latency_ms": 35,
        "input_price_per_mtok": 0.02,
        "output_price_per_mtok": 0.08,
        "context_window": 8192,
        "supports_tools": False,
    },
    {
        "name": "litellm-anthropic",
        "kind": "litellm",
        "public_model": "smart-chat",
        "model": "anthropic/claude-3-5-haiku-latest",
        "litellm_model": "anthropic/claude-3-5-haiku-latest",
        "api_key_env": "ANTHROPIC_API_KEY",
        "priority": 6,
        "weight": 1.0,
        "enabled": False,
        "base_latency_ms": 700,
        "input_price_per_mtok": 0.80,
        "output_price_per_mtok": 4.00,
        "context_window": 200000,
        "supports_tools": True,
    },
    {
        "name": "litellm-gemini",
        "kind": "litellm",
        "public_model": "smart-chat",
        "model": "gemini/gemini-2.0-flash",
        "litellm_model": "gemini/gemini-2.0-flash",
        "api_key_env": "GEMINI_API_KEY",
        "priority": 7,
        "weight": 1.0,
        "enabled": False,
        "base_latency_ms": 650,
        "input_price_per_mtok": 0.10,
        "output_price_per_mtok": 0.40,
        "context_window": 1000000,
        "supports_tools": True,
    },
    {
        "name": "litellm-openai",
        "kind": "litellm",
        "public_model": "smart-chat",
        "model": "openai/gpt-4o-mini",
        "litellm_model": "openai/gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
        "priority": 5,
        "weight": 1.0,
        "enabled": False,
        "base_latency_ms": 600,
        "input_price_per_mtok": 0.15,
        "output_price_per_mtok": 0.60,
        "context_window": 128000,
        "supports_tools": True,
    },
]


DEMO_REQUEST_CLASSES: list[dict[str, Any]] = [
    {
        "name": "default",
        "description": "Deployment priority and weight; no class override.",
        "preferences": [],
    },
    {
        "name": "standard",
        "description": "Balanced deployment policy.",
        "preferences": [],
    },
    {
        "name": "interactive",
        "description": "Latency-first; prefer the primary interactive deployment.",
        "max_attempts": 2,
        "preferences": [
            {"provider": "mock-primary", "priority": 10, "weight": 1.0},
            {"provider": "mock-secondary", "priority": 20, "weight": 1.0},
            {"provider": "mock-tertiary", "priority": 30, "weight": 1.0},
        ],
    },
    {
        "name": "batch",
        "description": "Cost-first for latency-tolerant work.",
        "preferences": [
            {"provider": "mock-tertiary", "priority": 10, "weight": 1.0},
            {"provider": "mock-secondary", "priority": 20, "weight": 1.0},
            {"provider": "mock-primary", "priority": 30, "weight": 1.0},
        ],
    },
    {
        "name": "high_reliability",
        "description": "Prefer the deployment with the strongest observed availability.",
        "max_attempts": 4,
        "preferences": [
            {"provider": "mock-secondary", "priority": 10, "weight": 1.0},
            {"provider": "mock-primary", "priority": 20, "weight": 1.0},
            {"provider": "mock-tertiary", "priority": 30, "weight": 1.0},
        ],
    },
    {
        "name": "cost_sensitive",
        "description": "Cheapest compatible deployment first.",
        "max_attempts": 3,
        "preferences": [
            {"provider": "mock-tertiary", "priority": 10, "weight": 1.0},
            {"provider": "mock-secondary", "priority": 20, "weight": 1.0},
            {"provider": "mock-primary", "priority": 30, "weight": 1.0},
        ],
    },
]


async def ensure_demo_providers(session: AsyncSession) -> int:
    created = 0
    for spec in DEMO_PROVIDERS:
        existing = (
            await session.execute(select(Provider).where(Provider.name == spec["name"]))
        ).scalar_one_or_none()
        if existing is not None:
            continue
        session.add(Provider(**spec))
        created += 1
    if created:
        await session.commit()
        log.info("seeded demo providers", extra={"extra_fields": {"created": created}})
    return created


async def ensure_request_classes(session: AsyncSession) -> int:
    created = 0
    for spec in DEMO_REQUEST_CLASSES:
        existing = await session.get(RequestClass, spec["name"])
        if existing is not None:
            continue
        session.add(RequestClass(**spec))
        created += 1
    if created:
        await session.commit()
        log.info("seeded request classes", extra={"extra_fields": {"created": created}})
    return created


async def ensure_bootstrap_key(
    session: AsyncSession,
    raw_key: str,
    tenant_name: str,
    *,
    rate_limit_rpm: int,
    daily_budget_usd: float,
    monthly_budget_usd: float,
) -> bool:
    prefix = extract_key_prefix(raw_key)
    if prefix is None:
        raise ValueError("SHG_BOOTSTRAP_API_KEY must look like shg_live_<8 hex chars>_<secret>")
    existing = (await session.execute(select(ApiKey).where(ApiKey.key_prefix == prefix))).scalar_one_or_none()
    if existing is not None:
        return False
    tenant = (await session.execute(select(Tenant).where(Tenant.name == tenant_name))).scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(
            name=tenant_name,
            rate_limit_rpm=rate_limit_rpm,
            daily_budget_usd=daily_budget_usd,
            monthly_budget_usd=monthly_budget_usd,
        )
        session.add(tenant)
        await session.flush()
    session.add(
        ApiKey(
            tenant_id=tenant.id,
            name="bootstrap",
            key_prefix=prefix,
            key_hash=hash_api_key(raw_key),
        )
    )
    await session.commit()
    log.info("bootstrap API key created", extra={"extra_fields": {"tenant": tenant.name}})
    return True
