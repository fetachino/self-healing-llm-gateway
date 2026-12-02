"""Async SQLAlchemy engine and session management."""

from __future__ import annotations

import ssl
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import event, exc, util
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool
from sqlalchemy.util.queue import Empty as QueueEmpty

from app import metrics
from app.config import get_settings
from app.models import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


class DBPoolCollector(Collector):
    """Read live pool saturation at scrape time so checkin ordering cannot stale it."""

    def collect(self) -> Any:
        engine = _engine
        if engine is None:
            return
        pool = cast(Any, engine.pool)
        try:
            checked_out = int(pool.checkedout())
            size = int(pool.size())
            overflow = max(0, int(pool.overflow()))
        except Exception:  # pragma: no cover - pool introspection is best effort during shutdown
            return
        yield GaugeMetricFamily(
            "shg_db_pool_checked_out",
            "Database connections currently checked out of the pool.",
            value=checked_out,
        )
        yield GaugeMetricFamily(
            "shg_db_pool_size",
            "Current database pool size, including retained connections.",
            value=size,
        )
        yield GaugeMetricFamily(
            "shg_db_pool_overflow",
            "Current database connections above the configured pool size.",
            value=overflow,
        )


metrics.REGISTRY.register(DBPoolCollector())


class InstrumentedAsyncAdaptedQueuePool(AsyncAdaptedQueuePool):
    """Queue pool that separates queue wait from physical connection creation.

    ``connect`` still records the end-to-end checkout duration for backwards
    compatibility. ``_do_get`` records only the time blocked on the pool queue,
    and ``_create_connection`` records the DBAPI connect/setup time. This mirrors
    SQLAlchemy's QueuePool._do_get implementation for the pinned version; both
    components have regression tests.
    """

    def _do_get(self) -> Any:
        use_overflow = self._max_overflow > -1
        wait = use_overflow and self._overflow >= self._max_overflow
        wait_started = time.perf_counter()
        try:
            entry = self._pool.get(wait, self._timeout)
        except QueueEmpty:
            metrics.DB_POOL_WAIT_SECONDS.observe(time.perf_counter() - wait_started)
        else:
            metrics.DB_POOL_WAIT_SECONDS.observe(time.perf_counter() - wait_started)
            return entry

        if use_overflow and self._overflow >= self._max_overflow:
            if not wait:
                return self._do_get()
            raise exc.TimeoutError(
                f"QueuePool limit of size {self.size()} overflow {self.overflow()} "
                f"reached, connection timed out, timeout {self._timeout:0.2f}",
                code="3o7r",
            )

        if self._inc_overflow():
            try:
                return self._create_connection()
            except BaseException:
                with util.safe_reraise():
                    self._dec_overflow()
                raise
        return self._do_get()

    def _create_connection(self) -> Any:
        started = time.perf_counter()
        try:
            return super()._create_connection()
        finally:
            metrics.DB_POOL_CONNECTION_CREATE_SECONDS.observe(time.perf_counter() - started)

    def connect(self) -> Any:
        started = time.perf_counter()
        try:
            connection = super().connect()
            return connection
        except SQLAlchemyTimeoutError:
            metrics.DB_POOL_CHECKOUT_TIMEOUTS.inc()
            raise
        finally:
            metrics.DB_POOL_CHECKOUT_SECONDS.observe(time.perf_counter() - started)


def instrument_pool_events(engine: AsyncEngine) -> None:
    """Attach pool lifecycle observers; the acquisition hook lives on the pool class."""
    event.listen(
        engine.sync_engine,
        "connect",
        lambda *_: metrics.DB_POOL_CONNECTIONS_CREATED.inc(),
    )
    event.listen(
        engine.sync_engine,
        "invalidate",
        lambda *_: metrics.DB_POOL_INVALIDATED.inc(),
    )


def _database_ssl_context() -> ssl.SSLContext | None:
    """Build a verifying mTLS context from the configured PEM files."""
    settings = get_settings()
    if not settings.database_ssl_ca_cert:
        return None
    paths = (
        settings.database_ssl_ca_cert,
        settings.database_ssl_client_cert,
        settings.database_ssl_client_key,
    )
    missing = [path for path in paths if not Path(path).is_file()]
    if missing:
        raise RuntimeError(f"PostgreSQL mTLS file not found: {missing[0]}")
    context = ssl.create_default_context(cafile=settings.database_ssl_ca_cert)
    context.load_cert_chain(settings.database_ssl_client_cert, settings.database_ssl_client_key)
    # Never allow a deployment flag to turn verification off. The certificate
    # must name the host in SHG_DATABASE_URL.
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _create_engine(url: str) -> AsyncEngine:
    kwargs: dict[str, object] = {"echo": get_settings().db_echo, "future": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["poolclass"] = InstrumentedAsyncAdaptedQueuePool
        settings = get_settings()
        kwargs["pool_size"] = max(1, settings.db_pool_size)
        kwargs["max_overflow"] = max(0, settings.db_max_overflow)
        kwargs["pool_timeout"] = max(1.0, settings.db_pool_timeout)
        ssl_context = _database_ssl_context()
        if ssl_context is not None:
            kwargs["connect_args"] = {"ssl": ssl_context}
    engine = create_async_engine(url, **kwargs)
    if url.startswith("sqlite"):
        return engine
    instrument_pool_events(engine)
    return engine


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = _create_engine(get_settings().database_url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False, class_=AsyncSession)
    return _session_factory


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_session_factory()() as session:
        yield session


async def create_all() -> None:
    """Create tables directly. Used by tests and local bootstrap, never by production deploys."""
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def drop_all() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.drop_all(sync_conn, checkfirst=True))


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


def reset_engine() -> None:
    """Force the next get_engine() call to rebuild from current settings (tests only)."""
    global _engine, _session_factory
    _engine = None
    _session_factory = None
