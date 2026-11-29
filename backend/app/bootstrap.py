"""Startup bootstrap for a fresh deployment (idempotent, no secrets logged)."""

from __future__ import annotations

from app.config import get_settings
from app.db import get_session_factory
from app.routing.class_config import bootstrap_request_classes
from app.seed import ensure_bootstrap_key, ensure_demo_providers, ensure_request_classes


async def bootstrap() -> None:
    settings = get_settings()
    async with get_session_factory()() as session:
        if settings.seed_demo_data:
            await ensure_demo_providers(session)
            await ensure_request_classes(session)
        await bootstrap_request_classes(session, settings)
        if settings.bootstrap_api_key is not None:
            await ensure_bootstrap_key(
                session,
                settings.bootstrap_api_key.get_secret_value(),
                settings.bootstrap_tenant_name,
                rate_limit_rpm=settings.default_rate_limit_rpm,
                daily_budget_usd=settings.default_daily_budget_usd,
                monthly_budget_usd=settings.default_monthly_budget_usd,
            )
