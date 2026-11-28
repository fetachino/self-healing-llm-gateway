"""Redis-backed shared state: rate limits, budgets, cache, idempotency, health, chaos and queue wake-ups."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as redis

from app.config import get_settings

HEALTH_TTL_SECONDS = 86_400
NOTIFY_KEY = "shg:queue:wake"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class RateDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: int


@dataclass(frozen=True, slots=True)
class Reservation:
    """Outcome of an idempotency-key reservation."""

    acquired: bool
    reason: str


_RATE_LIMIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
redis.call("ZREMRANGEBYSCORE", key, 0, now - window)
local count = redis.call("ZCARD", key)
if count >= limit then
  local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
  local reset = window
  if oldest[2] then
    reset = (tonumber(oldest[2]) + window) - now
  end
  return {0, 0, math.max(1, math.ceil(reset / 1000))}
end
redis.call("ZADD", key, now, member)
redis.call("PEXPIRE", key, window)
return {1, limit - count - 1, 0}
"""

_HEALTH_LUA = """
local prev = tonumber(redis.call("HGET", KEYS[1], "ewma_latency_ms") or "0")
local latency = tonumber(ARGV[2])
local alpha = tonumber(ARGV[5])
local ewma
if prev == 0 then
  ewma = latency
else
  ewma = alpha * latency + (1 - alpha) * prev
end
redis.call("HSET", KEYS[1], "ewma_latency_ms", string.format("%.3f", ewma), "last_updated", ARGV[4])
if ARGV[1] == "1" then
  redis.call("HINCRBY", KEYS[1], "successes", 1)
  redis.call("HSET", KEYS[1], "last_success_at", ARGV[4], "consecutive_failures", 0)
else
  redis.call("HINCRBY", KEYS[1], "failures", 1)
  redis.call("HINCRBY", KEYS[1], "consecutive_failures", 1)
  redis.call("HSET", KEYS[1], "last_failure_at", ARGV[4], "last_error_class", ARGV[3])
  if ARGV[3] == "timeout" then redis.call("HINCRBY", KEYS[1], "timeouts", 1) end
  if ARGV[3] == "rate_limit" then redis.call("HINCRBY", KEYS[1], "rate_limits", 1) end
end
redis.call("EXPIRE", KEYS[1], 86400)
return tostring(ewma)
"""

_IDEMPOTENCY_LUA = """
local current = redis.call("GET", KEYS[1])
if current then
  if current == ARGV[1] then
    return 1
  end
  return 2
end
redis.call("SET", KEYS[1], ARGV[1], "PX", ARGV[2])
return 0
"""

_CHAOS_LUA = """
local raw = redis.call("GET", KEYS[1])
if not raw then
  return false
end
local spec = cjson.decode(raw)
local now = tonumber(ARGV[1])
if type(spec["expires_at"]) == "number" and spec["expires_at"] < now then
  redis.call("DEL", KEYS[1])
  redis.call("SREM", KEYS[2], ARGV[2])
  return false
end
if type(spec["remaining"]) == "number" and spec["remaining"] <= 0 then
  redis.call("DEL", KEYS[1])
  redis.call("SREM", KEYS[2], ARGV[2])
  return false
end
if math.random() > tonumber(spec["rate"]) then
  return false
end
if type(spec["remaining"]) == "number" then
  spec["remaining"] = spec["remaining"] - 1
  redis.call("SET", KEYS[1], cjson.encode(spec))
end
return cjson.encode(spec)
"""


class StateStore:
    """Thin, typed facade over Redis. All cross-process coordination lives here."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client
        self._rate_script = client.register_script(_RATE_LIMIT_LUA)
        self._health_script = client.register_script(_HEALTH_LUA)
        self._idem_script = client.register_script(_IDEMPOTENCY_LUA)
        self._chaos_script = client.register_script(_CHAOS_LUA)

    @classmethod
    def from_settings(cls) -> StateStore:
        client: redis.Redis = redis.from_url(  # type: ignore[assignment]
            get_settings().redis_url, encoding="utf-8", decode_responses=True
        )
        return cls(client)

    async def ping(self) -> bool:
        try:
            return bool(await self.client.ping())
        except Exception:
            return False

    async def close(self) -> None:
        await self.client.close()

    # --- rate limiting --------------------------------------------------
    async def check_rate_limit(self, scope: str, limit: int, window_seconds: int = 60) -> RateDecision:
        now_ms = int(time.time() * 1000)
        window_ms = int(window_seconds * 1000)
        member = f"{now_ms}-{time.monotonic_ns()}"
        allowed, remaining, retry_after = await self._rate_script(
            keys=[f"shg:ratelimit:{scope}"],
            args=[now_ms, window_ms, max(1, limit), member],
        )
        return RateDecision(bool(int(allowed)), int(remaining), int(retry_after))

    # --- budgets --------------------------------------------------------
    @staticmethod
    def _budget_key(tenant_id: str, period: str) -> str:
        stamp = datetime.now(UTC)
        suffix = stamp.strftime("%Y-%m-%d") if period == "day" else stamp.strftime("%Y-%m")
        return f"shg:budget:{tenant_id}:{period}:{suffix}"

    async def get_spend(self, tenant_id: str, period: str) -> float:
        raw = await self.client.get(self._budget_key(tenant_id, period))
        return float(raw) if raw else 0.0

    async def add_spend(self, tenant_id: str, amount: float) -> None:
        if amount <= 0:
            return
        day_key = self._budget_key(tenant_id, "day")
        month_key = self._budget_key(tenant_id, "month")
        async with self.client.pipeline(transaction=False) as pipe:
            pipe.incrbyfloat(day_key, amount)
            pipe.expire(day_key, 172_800)
            pipe.incrbyfloat(month_key, amount)
            pipe.expire(month_key, 2_678_400)
            await pipe.execute()

    # --- cache ----------------------------------------------------------
    async def cache_get(self, key: str) -> dict[str, Any] | None:
        raw = await self.client.get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    async def cache_set(self, key: str, payload: dict[str, Any], ttl_seconds: int) -> None:
        await self.client.set(key, json.dumps(payload, default=str), ex=max(1, ttl_seconds))

    async def cache_delete(self, key: str) -> None:
        await self.client.delete(key)

    # --- idempotency ----------------------------------------------------
    async def reserve_idempotency(
        self, tenant_id: str, idempotency_key: str, fingerprint: str, ttl_seconds: int = 120
    ) -> Reservation:
        result = await self._idem_script(
            keys=[f"shg:idem:lock:{tenant_id}:{idempotency_key}"],
            args=[fingerprint, ttl_seconds * 1000],
        )
        code = int(result)
        if code == 0:
            return Reservation(True, "acquired")
        if code == 1:
            return Reservation(False, "in_progress")
        return Reservation(False, "key_reused_with_different_payload")

    async def get_idempotent_response(self, tenant_id: str, idempotency_key: str) -> dict[str, Any] | None:
        return await self.cache_get(f"shg:idem:resp:{tenant_id}:{idempotency_key}")

    async def store_idempotent_response(
        self, tenant_id: str, idempotency_key: str, payload: dict[str, Any], ttl_seconds: int = 86_400
    ) -> None:
        await self.cache_set(f"shg:idem:resp:{tenant_id}:{idempotency_key}", payload, ttl_seconds)

    async def complete_idempotency(
        self, tenant_id: str, idempotency_key: str, fingerprint: str, ttl_seconds: int = 86_400
    ) -> None:
        """Keep the key as a replay marker for the response retention window."""
        await self.client.set(
            f"shg:idem:lock:{tenant_id}:{idempotency_key}", fingerprint, ex=max(60, ttl_seconds)
        )

    async def release_idempotency(self, tenant_id: str, idempotency_key: str) -> None:
        await self.client.delete(f"shg:idem:lock:{tenant_id}:{idempotency_key}")

    # --- queue signal ---------------------------------------------------
    async def notify_queue(self) -> None:
        await self.client.lpush(NOTIFY_KEY, "1")
        await self.client.ltrim(NOTIFY_KEY, 0, 99)

    async def wait_for_queue_signal(self, timeout_seconds: float) -> None:
        await self.client.brpop([NOTIFY_KEY], timeout=max(1, int(timeout_seconds)))

    # --- chaos ----------------------------------------------------------
    async def set_chaos(self, provider: str, spec: dict[str, Any], ttl_seconds: int) -> None:
        await self.client.set(f"shg:chaos:{provider}", json.dumps(spec, default=str), ex=max(1, ttl_seconds))
        await self.client.sadd("shg:chaos:active", provider)

    async def delete_chaos(self, provider: str) -> None:
        await self.client.delete(f"shg:chaos:{provider}")
        await self.client.srem("shg:chaos:active", provider)

    async def get_chaos(self, provider: str) -> dict[str, Any] | None:
        raw = await self.client.get(f"shg:chaos:{provider}")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    async def draw_chaos(self, provider: str) -> dict[str, Any] | None:
        raw = await self._chaos_script(
            keys=[f"shg:chaos:{provider}", "shg:chaos:active"],
            args=[int(time.time()), provider],
        )
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    async def list_chaos(self) -> dict[str, dict[str, Any]]:
        providers = await self.client.smembers("shg:chaos:active")
        specs: dict[str, dict[str, Any]] = {}
        for provider in sorted(providers):
            spec = await self.get_chaos(provider)
            if spec:
                specs[provider] = spec
        return specs

    # --- provider health ------------------------------------------------
    async def record_health(
        self, provider: str, *, ok: bool, latency_ms: float, error_class: str | None
    ) -> float:
        raw = await self._health_script(
            keys=[f"shg:health:{provider}"],
            args=[
                "1" if ok else "0",
                f"{max(0.0, latency_ms):.3f}",
                error_class or "",
                _now_iso(),
                str(get_settings().health_ewma_alpha),
            ],
        )
        try:
            return float(raw)
        except (TypeError, ValueError):
            return latency_ms

    async def health_snapshot(self, provider: str) -> dict[str, Any]:
        data = await self.client.hgetall(f"shg:health:{provider}")
        snapshot = _normalize_health(data)
        snapshot["provider"] = provider
        return snapshot

    async def health_snapshots(self, providers: list[str]) -> dict[str, dict[str, Any]]:
        if not providers:
            return {}
        async with self.client.pipeline(transaction=False) as pipe:
            for provider in providers:
                pipe.hgetall(f"shg:health:{provider}")
            results = await pipe.execute()
        snapshots: dict[str, dict[str, Any]] = {}
        for provider, data in zip(providers, results, strict=True):
            snapshot = _normalize_health(data or {})
            snapshot["provider"] = provider
            snapshots[provider] = snapshot
        return snapshots


def _normalize_health(data: dict[str, Any]) -> dict[str, Any]:
    def as_int(name: str) -> int:
        try:
            return int(float(data.get(name, 0) or 0))
        except (TypeError, ValueError):
            return 0

    def as_float(name: str) -> float:
        try:
            return float(data.get(name, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    successes = as_int("successes")
    failures = as_int("failures")
    attempts = successes + failures
    return {
        "successes": successes,
        "failures": failures,
        "timeouts": as_int("timeouts"),
        "rate_limits": as_int("rate_limits"),
        "consecutive_failures": as_int("consecutive_failures"),
        "success_rate": round(successes / attempts, 4) if attempts else 1.0,
        "ewma_latency_ms": round(as_float("ewma_latency_ms"), 2),
        "last_success_at": data.get("last_success_at"),
        "last_failure_at": data.get("last_failure_at"),
        "last_error_class": data.get("last_error_class"),
    }


_STORE: StateStore | None = None


def get_store() -> StateStore:
    global _STORE
    if _STORE is None:
        _STORE = StateStore.from_settings()
    return _STORE


def set_store(store: StateStore | None) -> None:
    global _STORE
    _STORE = store
