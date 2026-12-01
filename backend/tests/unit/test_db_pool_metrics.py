"""Database pool instrumentation tests using a real async queue pool."""

from __future__ import annotations

import pytest
from app import db, metrics
from app.db import InstrumentedAsyncAdaptedQueuePool, instrument_pool_events
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine


async def test_pool_metrics_observe_wait_and_timeout() -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=InstrumentedAsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.05,
    )
    instrument_pool_events(engine)
    before_count = sum(bucket.get() for bucket in metrics.DB_POOL_CHECKOUT_SECONDS._buckets)  # type: ignore[attr-defined]
    before_created = metrics.DB_POOL_CONNECTIONS_CREATED._value.get()  # type: ignore[attr-defined]
    before_timeouts = metrics.DB_POOL_CHECKOUT_TIMEOUTS._value.get()  # type: ignore[attr-defined]
    before_wait_sum = metrics.DB_POOL_WAIT_SECONDS._sum.get()  # type: ignore[attr-defined]
    before_create_sum = metrics.DB_POOL_CONNECTION_CREATE_SECONDS._sum.get()  # type: ignore[attr-defined]
    before_wait_count = sum(bucket.get() for bucket in metrics.DB_POOL_WAIT_SECONDS._buckets)  # type: ignore[attr-defined]
    before_create_count = sum(bucket.get() for bucket in metrics.DB_POOL_CONNECTION_CREATE_SECONDS._buckets)  # type: ignore[attr-defined]
    try:
        async with engine.connect() as first:
            await first.execute(text("select 1"))
            with pytest.raises(SQLAlchemyTimeoutError):
                async with engine.connect():
                    pass
        after_count = sum(bucket.get() for bucket in metrics.DB_POOL_CHECKOUT_SECONDS._buckets)  # type: ignore[attr-defined]
        after_created = metrics.DB_POOL_CONNECTIONS_CREATED._value.get()  # type: ignore[attr-defined]
        after_timeouts = metrics.DB_POOL_CHECKOUT_TIMEOUTS._value.get()  # type: ignore[attr-defined]
        after_wait_sum = metrics.DB_POOL_WAIT_SECONDS._sum.get()  # type: ignore[attr-defined]
        after_create_sum = metrics.DB_POOL_CONNECTION_CREATE_SECONDS._sum.get()  # type: ignore[attr-defined]
        after_wait_count = sum(bucket.get() for bucket in metrics.DB_POOL_WAIT_SECONDS._buckets)  # type: ignore[attr-defined]
        after_create_count = sum(  # type: ignore[attr-defined]
            bucket.get() for bucket in metrics.DB_POOL_CONNECTION_CREATE_SECONDS._buckets
        )
        assert after_count >= before_count + 2
        assert after_created >= before_created + 1
        assert after_timeouts == before_timeouts + 1
        assert after_wait_count >= before_wait_count + 2
        assert after_create_count >= before_create_count + 1
        assert after_wait_sum > before_wait_sum + 0.04
        assert after_create_sum > before_create_sum
    finally:
        await engine.dispose()


def test_pool_collector_reports_live_saturation(monkeypatch) -> None:
    class FakePool:
        def checkedout(self) -> int:
            return 7

        def size(self) -> int:
            return 10

        def overflow(self) -> int:
            return 2

    class FakeEngine:
        pool = FakePool()

    monkeypatch.setattr(db, "_engine", FakeEngine())
    samples = {
        sample.name: sample.value for family in db.DBPoolCollector().collect() for sample in family.samples
    }
    assert samples["shg_db_pool_checked_out"] == 7
    assert samples["shg_db_pool_size"] == 10
    assert samples["shg_db_pool_overflow"] == 2
