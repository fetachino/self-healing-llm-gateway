from __future__ import annotations

import asyncio

from app.queue_service import QueueWorker


class _SignallingStore:
    async def wait_for_queue_signal(self, timeout_seconds: float) -> None:
        await asyncio.sleep(0.01)


class _BlockingStore:
    async def wait_for_queue_signal(self, timeout_seconds: float) -> None:
        await asyncio.sleep(timeout_seconds)


async def test_queue_wait_returns_when_redis_signal_arrives() -> None:
    worker = QueueWorker(None, store=_SignallingStore())  # type: ignore[arg-type]
    await asyncio.wait_for(worker._wait(30), timeout=1)


async def test_queue_wait_honours_stop_event() -> None:
    worker = QueueWorker(None, store=_BlockingStore())  # type: ignore[arg-type]
    worker._stop.set()
    await asyncio.wait_for(worker._wait(30), timeout=1)
