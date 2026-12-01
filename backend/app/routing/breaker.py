"""Distributed, latency-aware circuit breaker with explicit state transitions.

State and rolling observations live in Redis so every gateway worker makes the
same admission decision. The breaker evaluates error rate and p95 latency only
after a configurable minimum number of observations.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.config import get_settings
from app.db import get_session_factory
from app.metrics import (
    BREAKER_LATENCY_GUARDED,
    BREAKER_TRANSITIONS,
    PROVIDER_HEALTHY,
    observe_breaker_state,
)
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
local base = tonumber(ARGV[3])
local max_cd = tonumber(ARGV[4])
local mul = tonumber(ARGV[5])
local error_threshold = tonumber(ARGV[6])
local latency_threshold = tonumber(ARGV[7])
local min_obs = tonumber(ARGV[8])
local sample_count = tonumber(ARGV[9])
local error_rate = tonumber(ARGV[10])
local p95 = tonumber(ARGV[11])
local min_error_rate = tonumber(ARGV[12])
local hard_multiplier = tonumber(ARGV[13])
local state = redis.call("HGET", key, "state") or "closed"
if state == "open" then
  return {"open", "open", "0", "stale_success_ignored"}
end
if state == "half_open" then
  local ok = redis.call("HINCRBY", key, "probe_successes", 1)
  redis.call("HSET", key, "last_probe_result", "success", "last_probe_at", now)
  if ok >= required then
    redis.call("DEL", failures)
    redis.call("HSET", key, "state", "closed", "probes", 0,
      "probe_successes", 0, "escalations", 0, "opened_at", 0,
      "cooldown_ms", 0, "open_reason", "")
    redis.call("HDEL", key, "opened_error_rate", "opened_p95_ms", "opened_samples")
    return {"closed", "half_open", "0", "recovery_probes_succeeded"}
  end
  return {"half_open", "half_open", "0", "recovery_probe_succeeded"}
end
local reason = nil
local guarded = false
if sample_count >= min_obs then
  if error_threshold > 0 and error_rate >= error_threshold then
    reason = "error_rate_threshold"
  elseif latency_threshold > 0 and p95 >= latency_threshold then
    if error_rate >= min_error_rate or p95 >= latency_threshold * hard_multiplier then
      reason = "latency_p95_threshold"
    else
      guarded = true
    end
  end
end
if reason then
  local esc = redis.call("HINCRBY", key, "escalations", 1)
  local cd = base * (mul ^ (esc - 1))
  if cd > max_cd then cd = max_cd end
  redis.call("HSET", key, "state", "open", "opened_at", now,
    "cooldown_ms", cd, "probes", 0, "probe_successes", 0,
    "open_reason", reason, "opened_error_rate", error_rate,
    "opened_p95_ms", p95, "opened_samples", sample_count)
  return {"open", "closed", cd, reason}
end
if guarded then
  redis.call("HSET", key, "last_success_at", now, "last_latency_guard_at", now)
  return {"closed", "closed", "0", "latency_guarded"}
end
redis.call("HSET", key, "last_success_at", now)
return {"closed", "closed", "0", "success"}
"""

_FAILURE_LUA = """
local key = KEYS[1]
local failures = KEYS[2]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local legacy_threshold = tonumber(ARGV[3])
local base = tonumber(ARGV[4])
local max_cd = tonumber(ARGV[5])
local mul = tonumber(ARGV[6])
local member = ARGV[7]
local reason = ARGV[8]
local error_threshold = tonumber(ARGV[9])
local latency_threshold = tonumber(ARGV[10])
local min_obs = tonumber(ARGV[11])
local sample_count = tonumber(ARGV[12])
local error_rate = tonumber(ARGV[13])
local p95 = tonumber(ARGV[14])
local min_error_rate = tonumber(ARGV[15])
local hard_multiplier = tonumber(ARGV[16])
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
    "cooldown_ms", cd, "probes", 0, "probe_successes", 0,
    "open_reason", "recovery_probe_failed:" .. reason,
    "opened_error_rate", error_rate, "opened_p95_ms", p95,
    "opened_samples", sample_count, "last_probe_result", "failure",
    "last_probe_at", now)
  return {"open", "half_open", tostring(cd), count, "recovery_probe_failed:" .. reason}
end
if state == "open" then
  return {"open", "open", "0", count, "failure_while_open"}
end
local open_reason = nil
local guarded = false
if error_threshold <= 0 and latency_threshold <= 0 then
  if count >= legacy_threshold then
    open_reason = reason
  end
elseif sample_count >= min_obs then
  if error_threshold > 0 and error_rate >= error_threshold then
    open_reason = "error_rate_threshold"
  elseif latency_threshold > 0 and p95 >= latency_threshold then
    if error_rate >= min_error_rate or p95 >= latency_threshold * hard_multiplier then
      open_reason = "latency_p95_threshold"
    else
      guarded = true
    end
  end
end
if open_reason then
  local esc = redis.call("HINCRBY", key, "escalations", 1)
  local cd = base * (mul ^ (esc - 1))
  if cd > max_cd then cd = max_cd end
  redis.call("HSET", key, "state", "open", "opened_at", now,
    "cooldown_ms", cd, "probes", 0, "probe_successes", 0,
    "open_reason", open_reason, "opened_error_rate", error_rate,
    "opened_p95_ms", p95, "opened_samples", sample_count)
  return {"open", "closed", tostring(cd), count, open_reason}
end
if guarded then
  redis.call("HSET", key, "last_failure_at", now, "last_latency_guard_at", now)
  return {"closed", "closed", "0", count, "latency_guarded"}
end
redis.call("HSET", key, "last_failure_at", now)
return {"closed", "closed", "0", count, reason}
"""


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    error_rate_threshold: float
    latency_p95_threshold_ms: float
    latency_min_error_rate: float
    latency_hard_multiplier: float
    min_observations: int
    window_seconds: float
    cooldown_seconds: float
    max_cooldown_seconds: float
    cooldown_multiplier: float
    half_open_probes: int
    failure_threshold: int


def policy_for(deployment: Any | None = None) -> BreakerPolicy:
    settings = get_settings()

    def override(name: str, default: Any) -> Any:
        value = getattr(deployment, name, None) if deployment is not None else None
        return default if value is None else value

    return BreakerPolicy(
        error_rate_threshold=max(
            0.0,
            float(override("breaker_error_rate_threshold", settings.breaker_error_rate_threshold)),
        ),
        latency_p95_threshold_ms=max(
            0.0,
            float(override("breaker_p95_latency_ms", settings.breaker_p95_latency_ms)),
        ),
        latency_min_error_rate=min(
            1.0,
            max(0.0, float(settings.breaker_latency_min_error_rate)),
        ),
        latency_hard_multiplier=max(1.0, float(settings.breaker_latency_hard_multiplier)),
        min_observations=max(1, int(override("breaker_min_observations", settings.breaker_min_observations))),
        window_seconds=max(1.0, float(override("health_window_seconds", settings.breaker_window_seconds))),
        cooldown_seconds=max(
            0.0, float(override("breaker_cooldown_seconds", settings.breaker_cooldown_seconds))
        ),
        max_cooldown_seconds=max(0.0, float(settings.breaker_max_cooldown_seconds)),
        cooldown_multiplier=max(1.0, float(settings.breaker_cooldown_multiplier)),
        half_open_probes=max(1, int(settings.breaker_half_open_probes)),
        failure_threshold=max(1, int(settings.breaker_failure_threshold)),
    )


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
    open_reason: str | None = None
    probe_successes: int = 0
    required_probes: int = 0
    last_probe_result: str | None = None
    error_rate_threshold: float = 0.0
    latency_p95_threshold_ms: float = 0.0
    min_observations: int = 0
    opened_error_rate: float | None = None
    opened_p95_ms: float | None = None
    opened_samples: int | None = None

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
            "open_reason": self.open_reason,
            "probe_successes": self.probe_successes,
            "required_probes": self.required_probes,
            "last_probe_result": self.last_probe_result,
            "error_rate_threshold": self.error_rate_threshold,
            "latency_p95_threshold_ms": self.latency_p95_threshold_ms,
            "min_observations": self.min_observations,
            "opened_error_rate": self.opened_error_rate,
            "opened_p95_ms": self.opened_p95_ms,
            "opened_samples": self.opened_samples,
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

    async def permit(self, provider: str, *, policy: BreakerPolicy | None = None) -> Permit:
        policy = policy or policy_for()
        state, allowed = await self._acquire(
            keys=[f"shg:cb:{provider}"],
            args=[
                int(time.time() * 1000),
                int(policy.cooldown_seconds * 1000),
                int(policy.max_cooldown_seconds * 1000),
                policy.cooldown_multiplier,
                policy.half_open_probes,
                int(get_settings().request_timeout_seconds * 1000 * 2),
            ],
        )
        state_str = _text(state)
        allowed_str = _text(allowed)
        permit = Permit(allowed=allowed_str == "1", state=state_str, is_probe=state_str == HALF_OPEN)
        observe_breaker_state(provider, state_str)
        PROVIDER_HEALTHY.labels(provider=provider).set(1 if permit.allowed else 0)
        return permit

    async def record_success(
        self,
        provider: str,
        *,
        request_id: str | None = None,
        health: dict[str, Any] | None = None,
        policy: BreakerPolicy | None = None,
    ) -> None:
        policy = policy or policy_for()
        health = await self._health(provider, health)
        new_state, prev_state, _cooldown, reason = await self._success(
            keys=self._keys(provider),
            args=[
                int(time.time() * 1000),
                policy.half_open_probes,
                int(policy.cooldown_seconds * 1000),
                int(policy.max_cooldown_seconds * 1000),
                policy.cooldown_multiplier,
                policy.error_rate_threshold,
                policy.latency_p95_threshold_ms,
                policy.min_observations,
                _health_int(health, "sample_count"),
                _health_float(health, "error_rate"),
                _health_float(health, "p95_ms"),
                policy.latency_min_error_rate,
                policy.latency_hard_multiplier,
            ],
        )
        await self._settle(provider, _text(new_state), _text(prev_state), _text(reason), request_id)

    async def record_failure(
        self,
        provider: str,
        *,
        error_class: str,
        request_id: str | None = None,
        health: dict[str, Any] | None = None,
        policy: BreakerPolicy | None = None,
    ) -> None:
        policy = policy or policy_for()
        health = await self._health(provider, health)
        new_state, prev_state, cooldown, _count, reason = await self._failure(
            keys=self._keys(provider),
            args=[
                int(time.time() * 1000),
                int(policy.window_seconds * 1000),
                policy.failure_threshold,
                int(policy.cooldown_seconds * 1000),
                int(policy.max_cooldown_seconds * 1000),
                policy.cooldown_multiplier,
                f"{time.time_ns()}:{uuid4().hex}",
                error_class,
                policy.error_rate_threshold,
                policy.latency_p95_threshold_ms,
                policy.min_observations,
                _health_int(health, "sample_count"),
                _health_float(health, "error_rate"),
                _health_float(health, "p95_ms"),
                policy.latency_min_error_rate,
                policy.latency_hard_multiplier,
            ],
        )
        await self._settle(provider, _text(new_state), _text(prev_state), _text(reason), request_id)

    async def _health(self, provider: str, health: dict[str, Any] | None) -> dict[str, Any]:
        if health is not None:
            return health
        try:
            return await self.store.health_snapshot(provider)
        except Exception:
            return {}

    async def _settle(
        self, provider: str, new_state: str, prev_state: str, reason: str, request_id: str | None
    ) -> None:
        observe_breaker_state(provider, new_state)
        PROVIDER_HEALTHY.labels(provider=provider).set(0 if new_state == OPEN else 1)
        if reason == "latency_guarded":
            BREAKER_LATENCY_GUARDED.labels(provider=provider).inc()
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
        # Recovery probes prove the provider can serve again. Start a fresh
        # rolling window so pre-recovery failures cannot immediately re-trip the
        # breaker on the first post-recovery success.
        if prev_state == HALF_OPEN and new_state == CLOSED:
            await self.store.clear_health(provider)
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
            mapping={
                "state": CLOSED,
                "probes": 0,
                "probe_successes": 0,
                "escalations": 0,
                "opened_at": 0,
                "cooldown_ms": 0,
                "open_reason": "",
                "last_probe_result": "",
            },
        )
        await self.store.client.hdel(
            f"shg:cb:{provider}",
            "opened_error_rate",
            "opened_p95_ms",
            "opened_samples",
            "last_probe_at",
        )
        await self.store.client.delete(f"shg:cb:fail:{provider}")
        await self.store.clear_health(provider)
        observe_breaker_state(provider, CLOSED)
        PROVIDER_HEALTHY.labels(provider=provider).set(1)
        if previous.state != CLOSED:
            await self._persist(provider, previous.state, CLOSED, reason, None)

    async def snapshot(self, provider: str, *, policy: BreakerPolicy | None = None) -> BreakerSnapshot:
        policy = policy or policy_for()
        data = await self.store.client.hgetall(f"shg:cb:{provider}")
        now_ms = int(time.time() * 1000)
        window_ms = int(policy.window_seconds * 1000)
        failures = await self.store.client.zcount(f"shg:cb:fail:{provider}", now_ms - window_ms, "+inf")
        state = _text(data.get("state") or CLOSED)
        opened_at = _to_float(data.get("opened_at"))
        stored_cooldown = _optional_float(data.get("cooldown_ms"))
        cooldown_ms = (
            0
            if state == CLOSED
            else (
                int(stored_cooldown) if stored_cooldown is not None else int(policy.cooldown_seconds * 1000)
            )
        )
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
            open_reason=_text(data.get("open_reason") or "") or None,
            probe_successes=int(_to_float(data.get("probe_successes"))),
            required_probes=policy.half_open_probes,
            last_probe_result=_text(data.get("last_probe_result") or "") or None,
            error_rate_threshold=policy.error_rate_threshold,
            latency_p95_threshold_ms=policy.latency_p95_threshold_ms,
            min_observations=policy.min_observations,
            opened_error_rate=_optional_float(data.get("opened_error_rate")),
            opened_p95_ms=_optional_float(data.get("opened_p95_ms")),
            opened_samples=_optional_int(data.get("opened_samples")),
        )

    async def snapshots(
        self, providers: list[str], *, policies: dict[str, BreakerPolicy] | None = None
    ) -> dict[str, BreakerSnapshot]:
        policies = policies or {}
        return {
            provider: await self.snapshot(provider, policy=policies.get(provider)) for provider in providers
        }


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    parsed = _optional_float(value)
    return int(parsed) if parsed is not None else None


def _health_int(health: dict[str, Any] | None, name: str) -> int:
    try:
        return int(float((health or {}).get(name, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _health_float(health: dict[str, Any] | None, name: str) -> float:
    try:
        return float((health or {}).get(name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
