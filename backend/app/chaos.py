"""Controllable fault injection applied at the routing boundary.

Specs live in Redis so every worker observes the same fault, and are only writable
through the chaos-key protected control plane.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

from app.errors import ErrorClass, GatewayError
from app.redis_state import StateStore, get_store

log = logging.getLogger(__name__)

CHAOS_MODES = (
    "timeout",
    "rate_limit",
    "server_error",
    "unavailable",
    "slow",
    "connection_error",
)


@dataclass(frozen=True, slots=True)
class ChaosEffect:
    mode: str
    latency_ms: int
    note: str


class ChaosManager:
    def __init__(self, store: StateStore | None = None) -> None:
        self.store = store or get_store()

    async def draw(self, provider: str) -> ChaosEffect | None:
        spec = await self.store.draw_chaos(provider)
        if not spec:
            return None
        mode = str(spec.get("mode", ""))
        if mode not in CHAOS_MODES:
            return None
        return ChaosEffect(
            mode=mode,
            latency_ms=int(spec.get("latency_ms", 0) or 0),
            note=str(spec.get("note", "")),
        )

    async def apply(self, provider: str, effect: ChaosEffect) -> None:
        """Apply a fault. Slow faults sleep and return; failure faults raise provider-shaped errors."""
        delay_ms = effect.latency_ms or 250
        log.warning(
            "chaos fault injected",
            extra={"provider": provider, "extra_fields": {"mode": effect.mode, "latency_ms": delay_ms}},
        )
        if effect.mode == "slow":
            await asyncio.sleep(delay_ms / 1000)
            return
        if effect.mode == "timeout":
            await asyncio.sleep(min(delay_ms, 10_000) / 1000)
            raise GatewayError(
                f"Chaos: provider {provider} timed out",
                code="upstream_timeout",
                status_code=504,
                error_class=ErrorClass.TIMEOUT,
                retryable=True,
                details={"provider": provider, "chaos": True},
            )
        if effect.mode == "rate_limit":
            raise GatewayError(
                f"Chaos: provider {provider} returned 429",
                code="upstream_rate_limited",
                status_code=429,
                error_class=ErrorClass.RATE_LIMIT,
                retryable=True,
                details={"provider": provider, "chaos": True},
            )
        if effect.mode == "unavailable":
            raise GatewayError(
                f"Chaos: provider {provider} returned 503",
                code="upstream_unavailable",
                status_code=503,
                error_class=ErrorClass.UNAVAILABLE,
                retryable=True,
                details={"provider": provider, "chaos": True},
            )
        if effect.mode == "connection_error":
            raise GatewayError(
                f"Chaos: connection to {provider} refused",
                code="upstream_connection_error",
                status_code=502,
                error_class=ErrorClass.CONNECTION,
                retryable=True,
                details={"provider": provider, "chaos": True},
            )
        raise GatewayError(
            f"Chaos: provider {provider} returned 500",
            code="upstream_server_error",
            status_code=500,
            error_class=ErrorClass.SERVER_ERROR,
            retryable=True,
            details={"provider": provider, "chaos": True},
        )

    async def inject(
        self,
        provider: str,
        *,
        mode: str,
        rate: float = 1.0,
        latency_ms: int = 0,
        duration_seconds: int = 120,
        remaining: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        if mode not in CHAOS_MODES:
            raise ValueError(f"unsupported chaos mode: {mode}")
        now = time.time()
        spec = {
            "provider": provider,
            "mode": mode,
            "rate": max(0.0, min(1.0, rate)),
            "latency_ms": max(0, latency_ms),
            "remaining": remaining,
            "expires_at": now + max(1, duration_seconds),
            "note": note[:280],
            "created_at": now,
            "nonce": random.randint(0, 1_000_000),  # noqa: S311 - nonce only busts cache,
        }
        await self.store.set_chaos(provider, spec, ttl_seconds=max(1, duration_seconds) + 5)
        return spec

    async def clear(self, provider: str) -> None:
        await self.store.delete_chaos(provider)

    async def active(self) -> dict[str, dict[str, Any]]:
        return await self.store.list_chaos()
