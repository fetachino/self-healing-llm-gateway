"""Shared fixtures. Unit tests need nothing; API tests use one deterministic loop."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

os.environ["SHG_ENVIRONMENT"] = "test"
os.environ["SHG_DATABASE_URL"] = os.environ.get(
    "SHG_TEST_DATABASE_URL",
    f"sqlite+aiosqlite:///{(Path(__file__).parent / '.pytest-gateway.db').as_posix()}",
)
os.environ["SHG_REDIS_URL"] = os.environ.get("SHG_TEST_REDIS_URL", "redis://localhost:6379/15")
os.environ["SHG_ADMIN_API_KEY"] = "test-admin-key"
os.environ["SHG_CHAOS_API_KEY"] = "test-chaos-key"
os.environ["SHG_CHAOS_ENABLED"] = "true"
os.environ["SHG_SEED_DEMO_DATA"] = "true"
os.environ["SHG_BOOTSTRAP_API_KEY"] = "shg_live_7e570001_test-secret-0123456789"
os.environ["SHG_LOG_LEVEL"] = "WARNING"
os.environ["SHG_LOG_JSON"] = "false"
os.environ["SHG_QUEUE_ENABLED"] = "true"

import httpx
import pytest
from app.config import get_settings
from app.db import create_all, dispose_engine, drop_all, reset_engine
from app.redis_state import get_store, set_store
from sqlalchemy.exc import OperationalError

API_KEY = os.environ["SHG_BOOTSTRAP_API_KEY"]
ADMIN_HEADERS = {"X-Admin-Key": "test-admin-key"}
CHAOS_HEADERS = {"X-Chaos-Key": "test-chaos-key"}
AUTH_HEADERS = {"Authorization": f"Bearer {API_KEY}"}


def pytest_collection_modifyitems(config, items):
    """Fail fast outside tests: the fixture resets the schema."""
    settings = get_settings()
    assert settings.environment == "test", "tests must run with SHG_ENVIRONMENT=test"


async def _drop_with_retry() -> None:
    for attempt in range(6):
        try:
            await drop_all()
            return
        except OperationalError:
            if attempt == 5:
                raise
            await asyncio.sleep(0.2)


@pytest.fixture
async def client(tmp_path):
    """Fresh schema and Redis keyspace per test, all on one event loop."""
    from app.api.gateway import reset_router
    from app.main import create_app
    from app.queue_service import reset_worker

    settings = get_settings()
    reset_router()
    reset_worker()
    set_store(None)
    await dispose_engine()
    if settings.database_url.startswith("sqlite"):
        settings.database_url = f"sqlite+aiosqlite:///{(tmp_path / 'gateway.db').as_posix()}"
        reset_engine()
        await create_all()
    else:
        await _drop_with_retry()
        await create_all()
    store = get_store()
    await store.client.flushdb()
    app = create_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as http:
            yield http
    reset_router()
    reset_worker()
    set_store(None)
    await dispose_engine()
    # Let aiosqlite worker threads finish queuing callbacks while this loop is alive.
    await asyncio.sleep(0.05)
