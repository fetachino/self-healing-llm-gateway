"""Startup bootstrap for a fresh deployment (idempotent, no secrets logged)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.routing.class_config import bootstrap_request_classes
from app.seed import ensure_bootstrap_key, ensure_demo_providers, ensure_request_classes


@asynccontextmanager
async def _startup_lock() -> AsyncIterator[None]:
    """Serialize seed/upsert work when several workers start together.

    A session-level advisory lock is tied to one checked-out connection, so we
    hold that connection for the whole bootstrap instead of using a transaction
    lock that would be released by the seed helpers' commits.
    """
    async with get_engine().connect() as connection:
        if connection.dialect.name == "postgresql":
            await connection.execute(text("SELECT pg_advisory_lock(hashtext('shg-bootstrap'))"))
        try:
            yield
        finally:
            if connection.dialect.name == "postgresql":
                await connection.execute(text("SELECT pg_advisory_unlock(hashtext('shg-bootstrap'))"))


async def bootstrap() -> None:
    settings = get_settings()
    async with _startup_lock(), get_session_factory()() as session:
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
