"""Distributed circuit breaker with explicit CLOSED / OPEN / HALF_OPEN transitions.

State lives in Redis so every gateway worker makes the same admission decision.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from app.config import get_settings
from app.db import get_session_factory
from app.metrics import BREAKER_TRANSITIONS, PROVIDER_HEALTHY, observe_breaker_state
from app.models import BreakerTransition
from app.redis_state import StateStore, get_store

log = logging.getLogger(__name__)

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"

_ACQUIRE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local base = tonumber(ARGV[2])
local max_cd = tonumber(ARGV[3])
local mul = tonumber(ARGV[4])
local max_probes = tonumber(ARGV[5])
local probe_batch_ttl = tonumber(ARGV[6])
local state = redis.call("HGET", key, "state") or "closed"
if state == "open" then
  local opened = tonumber(redis.call("HGET", key, "opened_at") or "0")
  local cd = tonumber(redis.call("HGET", key, "cooldown_ms") or base)
  if now >= opened + cd then
    redis.call("HSET", key, "state", "half_open", "probes", 1, "probe_successes", 0, "half_opened_at", now)
    return {"half_open", "1"}
  end
  return {"open", "0"}
end
if state == "half_open" then
  local opened = tonumber(redis.call("HGET", key, "half_opened_at") or "0")
  if opened > 0 and (now - opened) > probe_batch_ttl then
    redis.call("HSET", key, "probes", 0, "probe_successes", 0, "half_opened_at", now)
  end
  local probes = tonumber(redis.call("HGET", key, "probes") or "0")
  if probes >= max_probes then
    return {"half_open", "0"}
  end
  redis.call("HINCRBY", key, "probes", 1)
  return {"half_open", "1"}
end
return {"closed", "1"}
"""

_SUCCESS_LUA = """
local key = KEYS[1]
local failures = KEYS[2]
local now = tonumber(ARGV[1])
local required = tonumber(ARGV[2])
local state = redis.call("HGET", key, "state") or "closed"
if state == "open" then
  return {"open", "open", "stale_success_ignored"}
end
if state == "half_open" then
  local ok = redis.call("HINCRBY", key, "probe_successes", 1)
  if ok >= required then
    redis.call("DEL", failures)
    redis.call("HSET", key, "state", "closed", "probes", 0,
      "probe_successes", 0, "escalations", 0, "opened_at", 0)
    return {"closed", "half_open", "recovery_probes_succeeded"}
  end
  return {"half_open", "half_open", "recovery_probe_succeeded"}
end
return {"closed", "closed", "success"}
"""

_FAILURE_LUA = """
local key = KEYS[1]
local failures = KEYS[2]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local threshold = tonumber(ARGV[3])
local base = tonumber(ARGV[4])
local max_cd = tonumber(ARGV[5])
local mul = tonumber(ARGV[6])
local member = ARGV[7]
local reason = ARGV[8]
local state = redis.call("HGET", key, "state") or "closed"
redis.call("ZADD", failures, now, member)
redis.call("ZREMRANGEBYSCORE", failures, 0, now - window)
redis.call("PEXPIRE", failures, window * 4)
local count = redis.call("ZCARD", failures)
if state == "half_open" then
  local esc = redis.call("HINCRBY", key, "escalations", 1)
  local cd = base * (mul ^ (esc - 1))
  if cd > max_cd then cd = max_cd end
  redis.call("HSET", key, "state", "open", "opened_at", now,
    "cooldown_ms", cd, "probes", 0, "probe_successes", 0)
  return {"open", "half_open", tostring(cd), count, "recovery_probe_failed:" .. reason}
end
if state == "open" then
  return {"open", "open", "0", count, "failure_while_open"}
end
if count >= threshold then
  local esc = redis.call("HINCRBY", key, "escalations", 1)
  local cd = base * (mul ^ (esc - 1))
  if cd > max_cd then cd = max_cd end
  redis.call("HSET", key, "state", "open", "opened_at", now,
    "cooldown_ms", cd, "probes", 0, "probe_successes", 0)
  return {"open", "closed", tostring(cd), count, reason}
end
redis.call("HSET", key, "last_failure_at", now)
return {"closed", "closed", "0", count, reason}
"""


@dataclass(frozen=True, slots=True)
class Permit:
    allowed: bool
    state: str
    is_probe: bool


@dataclass(frozen=True, slots=True)
class BreakerSnapshot:
    provider: str
    state: str
    failures_in_window: int
    cooldown_ms: int
    cooldown_remaining_ms: int
    escalations: int
    probes: int

    @property
    def healthy(self) -> bool:
        return self.state != OPEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "state": self.state,
            "failures_in_window": self.failures_in_window,
            "cooldown_ms": self.cooldown_ms,
            "cooldown_remaining_ms": self.cooldown_remaining_ms,
            "escalations": self.escalations,
            "probes": self.probes,
            "healthy": self.healthy,
        }


class CircuitBreaker:
    def __init__(self, store: StateStore | None = None, *, on_transition: Any = None) -> None:
        self.store = store or get_store()
        self._on_transition = on_transition
        self._acquire = self.store.client.register_script(_ACQUIRE_LUA)
        self._success = self.store.client.register_script(_SUCCESS_LUA)
        self._failure = self.store.client.register_script(_FAILURE_LUA)

    @staticmethod
    def _keys(provider: str) -> list[str]:
        return [f"shg:cb:{provider}", f"shg:cb:fail:{provider}"]

    async def permit(self, provider: str) -> Permit:
        settings = get_settings()
        state, allowed = await self._acquire(
            keys=[f"shg:cb:{provider}"],
            args=[
                int(time.time() * 1000),
                int(settings.breaker_cooldown_seconds * 1000),
                int(settings.breaker_max_cooldown_seconds * 1000),
                settings.breaker_cooldown_multiplier,
                settings.breaker_half_open_probes,
                int(settings.request_timeout_seconds * 1000 * 2),
            ],
        )
        state_str = state.decode() if isinstance(state, bytes) else str(state)
        allowed_str = allowed.decode() if isinstance(allowed, bytes) else str(allowed)
        permit = Permit(allowed=allowed_str == "1", state=state_str, is_probe=state_str == HALF_OPEN)
        observe_breaker_state(provider, state_str)
        PROVIDER_HEALTHY.labels(provider=provider).set(1 if permit.allowed else 0)
        return permit

    async def record_success(self, provider: str, *, request_id: str | None = None) -> None:
        settings = get_settings()
        new_state, prev_state, reason = await self._success(
            keys=self._keys(provider),
            args=[int(time.time() * 1000), settings.breaker_half_open_probes],
        )
        await self._settle(provider, _text(new_state), _text(prev_state), _text(reason), request_id)

    async def record_failure(self, provider: str, *, error_class: str, request_id: str | None = None) -> None:
        settings = get_settings()
        new_state, prev_state, cooldown, _count, reason = await self._failure(
            keys=self._keys(provider),
            args=[
                int(time.time() * 1000),
                int(settings.breaker_window_seconds * 1000),
                settings.breaker_failure_threshold,
                int(settings.breaker_cooldown_seconds * 1000),
                int(settings.breaker_max_cooldown_seconds * 1000),
                settings.breaker_cooldown_multiplier,
                f"{time.time_ns()}",
                error_class,
            ],
        )
        await self._settle(provider, _text(new_state), _text(prev_state), _text(reason), request_id)

    async def _settle(
        self, provider: str, new_state: str, prev_state: str, reason: str, request_id: str | None
    ) -> None:
        observe_breaker_state(provider, new_state)
        PROVIDER_HEALTHY.labels(provider=provider).set(0 if new_state == OPEN else 1)
        if new_state == prev_state:
            return
        BREAKER_TRANSITIONS.labels(provider=provider, from_state=prev_state, to_state=new_state).inc()
        log.warning(
            "circuit breaker transition",
            extra={
                "provider": provider,
                "request_id": request_id,
                "extra_fields": {"from": prev_state, "to": new_state, "reason": reason},
            },
        )
        await self._persist(provider, prev_state, new_state, reason, request_id)
        if self._on_transition is not None:
            await self._on_transition(provider, prev_state, new_state, reason)

    async def _persist(
        self, provider: str, prev_state: str, new_state: str, reason: str, request_id: str | None
    ) -> None:
        try:
            async with get_session_factory()() as session:
                session.add(
                    BreakerTransition(
                        provider=provider,
                        from_state=prev_state,
                        to_state=new_state,
                        reason=reason[:200],
                        request_id=request_id,
                    )
                )
                await session.commit()
        except Exception:
            log.exception("failed to persist circuit breaker transition", extra={"provider": provider})

    async def reset(self, provider: str, reason: str = "manual_reset") -> None:
        previous = await self.snapshot(provider)
        await self.store.client.hset(
            f"shg:cb:{provider}",
            mapping={"state": CLOSED, "probes": 0, "probe_successes": 0, "escalations": 0, "opened_at": 0},
        )
        await self.store.client.delete(f"shg:cb:fail:{provider}")
        observe_breaker_state(provider, CLOSED)
        PROVIDER_HEALTHY.labels(provider=provider).set(1)
        if previous.state != CLOSED:
            await self._persist(provider, previous.state, CLOSED, reason, None)

    async def snapshot(self, provider: str) -> BreakerSnapshot:
        settings = get_settings()
        data = await self.store.client.hgetall(f"shg:cb:{provider}")
        now_ms = int(time.time() * 1000)
        window_ms = int(settings.breaker_window_seconds * 1000)
        failures = await self.store.client.zcount(f"shg:cb:fail:{provider}", now_ms - window_ms, "+inf")
        state = _text(data.get("state") or CLOSED)
        opened_at = _to_float(data.get("opened_at"))
        cooldown_ms = int(_to_float(data.get("cooldown_ms")) or settings.breaker_cooldown_seconds * 1000)
        remaining = 0
        if state == OPEN and opened_at:
            remaining = max(0, int(opened_at + cooldown_ms - time.time() * 1000))
        return BreakerSnapshot(
            provider=provider,
            state=state,
            failures_in_window=int(failures or 0),
            cooldown_ms=cooldown_ms,
            cooldown_remaining_ms=remaining,
            escalations=int(_to_float(data.get("escalations"))),
            probes=int(_to_float(data.get("probes"))),
        )

    async def snapshots(self, providers: list[str]) -> dict[str, BreakerSnapshot]:
        return {provider: await self.snapshot(provider) for provider in providers}


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
