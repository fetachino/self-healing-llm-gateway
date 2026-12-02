"""Redis-backed shared state: rate limits, budgets, cache, idempotency, health, chaos and queue wake-ups."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import redis.asyncio as redis
from redis.asyncio.sentinel import Sentinel

from app.config import get_settings
from app.stats import percentile

log = logging.getLogger(__name__)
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


_QUEUE_POP_LUA = """
local ids = redis.call("ZRANGEBYSCORE", KEYS[1], "-inf", ARGV[1], "LIMIT", 0, ARGV[2])
if #ids > 0 then
  redis.call("ZREM", KEYS[1], unpack(ids))
end
return ids
"""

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

_HEALTH_SAMPLE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[2])
redis.call("LPUSH", key, ARGV[1])
redis.call("LTRIM", key, 0, limit - 1)
redis.call("EXPIRE", key, tonumber(ARGV[3]))
-- Aggregate the window in Redis so the hot request path does not decode
-- hundreds of JSON samples in Python after every provider attempt.
local cutoff = tonumber(ARGV[4]) - tonumber(ARGV[5])
local raw = redis.call("LRANGE", key, 0, limit - 1)
local latencies = {}
local failures = 0
for _, item in ipairs(raw) do
  local ok, sample = pcall(cjson.decode, item)
  if ok and type(sample) == "table" then
    local ts = tonumber(sample["ts"] or 0)
    if ts >= cutoff then
      local latency = tonumber(sample["latency_ms"] or 0)
      latencies[#latencies + 1] = latency
      if not sample["ok"] then failures = failures + 1 end
    end
  end
end
local count = #latencies
local p95 = 0
if count > 0 then
  table.sort(latencies)
  if count == 1 then
    p95 = latencies[1]
  else
    local position = (count - 1) * 0.95
    local low = math.floor(position) + 1
    local high = math.ceil(position) + 1
    p95 = latencies[low]
    if low ~= high then
      p95 = latencies[low] + (latencies[high] - latencies[low]) * (position - math.floor(position))
    end
  end
end
return {count, failures, tostring(p95)}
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


def _redis_tls_kwargs() -> dict[str, Any]:
    """Return a complete verifying mTLS bundle for Redis and Sentinel."""
    settings = get_settings()
    if not settings.redis_ssl_ca_cert:
        return {}
    paths = (
        settings.redis_ssl_ca_cert,
        settings.redis_ssl_client_cert,
        settings.redis_ssl_client_key,
    )
    missing = [path for path in paths if not Path(path).is_file()]
    if missing:
        raise RuntimeError(f"Redis mTLS file not found: {missing[0]}")
    return {
        "ssl_ca_certs": settings.redis_ssl_ca_cert,
        "ssl_certfile": settings.redis_ssl_client_cert,
        "ssl_keyfile": settings.redis_ssl_client_key,
        "ssl_cert_reqs": "required",
        "ssl_check_hostname": True,
    }


class StateStore:
    """Thin, typed facade over Redis. All cross-process coordination lives here."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client
        self._rate_script = client.register_script(_RATE_LIMIT_LUA)
        self._health_script = client.register_script(_HEALTH_LUA)
        self._health_sample_script = client.register_script(_HEALTH_SAMPLE_LUA)
        self._idem_script = client.register_script(_IDEMPOTENCY_LUA)
        self._chaos_script = client.register_script(_CHAOS_LUA)
        self._queue_pop_script = client.register_script(_QUEUE_POP_LUA)

    @classmethod
    def from_settings(cls) -> StateStore:
        settings = get_settings()
        tls_kwargs = _redis_tls_kwargs()
        sentinel_hosts = settings.redis_sentinel_hosts.strip()
        if sentinel_hosts:
            parsed = urlparse(settings.redis_url)
            hosts: list[tuple[str, int]] = []
            for item in sentinel_hosts.split(","):
                host, _, port = item.strip().partition(":")
                if host:
                    hosts.append((host, int(port or "26379")))
            if not hosts:
                raise ValueError("SHG_REDIS_SENTINEL_HOSTS contains no usable host")
            # Sentinel uses the generic Redis class, so TLS is explicit here;
            # a direct URL uses rediss:// and SSLConnection rejects a separate
            # ssl=True flag.
            sentinel_tls = {**tls_kwargs, "ssl": True} if tls_kwargs else {}
            sentinel_kwargs: dict[str, Any] = dict(sentinel_tls)
            if settings.redis_sentinel_password:
                sentinel_kwargs["password"] = settings.redis_sentinel_password
            sentinel = Sentinel(
                hosts,
                socket_timeout=settings.redis_sentinel_socket_timeout_seconds,
                sentinel_kwargs=sentinel_kwargs or None,
                **sentinel_tls,
            )
            sentinel_client = sentinel.master_for(
                settings.redis_sentinel_master,
                db=int(parsed.path.lstrip("/") or 0),
                password=parsed.password or None,
                encoding="utf-8",
                decode_responses=True,
            )
            return cls(sentinel_client)
        client: redis.Redis = redis.from_url(  # type: ignore[assignment]
            settings.redis_url, encoding="utf-8", decode_responses=True, **tls_kwargs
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

    # --- queue index ----------------------------------------------------
    async def queue_schedule(self, job_id: str, due_at: float, key: str) -> None:
        """Add or move a pending job in the due index (idempotent)."""
        await self.client.zadd(key, {job_id: due_at})

    async def queue_forget(self, job_id: str, key: str) -> None:
        await self.client.zrem(key, job_id)

    async def queue_pop_due(self, key: str, now: float, limit: int = 10) -> list[str]:
        raw = await self._queue_pop_script(keys=[key], args=[now, max(1, limit)])
        return [item.decode("utf-8") if isinstance(item, bytes) else str(item) for item in raw]

    async def queue_size(self, key: str) -> int:
        return int(await self.client.zcard(key))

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
        self,
        provider: str,
        *,
        ok: bool,
        latency_ms: float,
        error_class: str | None,
        window_seconds: float | None = None,
        max_samples: int | None = None,
    ) -> dict[str, Any] | None:
        """Append one bounded rolling observation and return the new window.

        The list write, trim and expiry execute atomically in Redis. A Redis
        outage returns None so the request path can fail open instead of making
        an otherwise-routable request impossible.
        """
        settings = get_settings()
        window = float(window_seconds or settings.health_window_seconds)
        maximum = int(max_samples or settings.health_max_samples)
        now_ms = int(time.time() * 1000)
        sample = {
            "ts": now_ms,
            "ok": bool(ok),
            "latency_ms": round(max(0.0, latency_ms), 3),
            "error_class": error_class,
        }
        ttl = max(60, int(window * 2))
        try:
            count, failures, p95 = await self._health_sample_script(
                keys=[f"shg:health:samples:{provider}"],
                args=[
                    json.dumps(sample, separators=(",", ":")),
                    max(1, maximum),
                    ttl,
                    now_ms,
                    int(window * 1000),
                ],
            )
            count = int(count)
            failures = int(failures)
            return {
                "provider": provider,
                "sample_count": count,
                "successes": count - failures,
                "failures": failures,
                "success_rate": 1.0 if count == 0 else (count - failures) / count,
                "error_rate": 0.0 if count == 0 else failures / count,
                "p95_ms": float(p95),
                "window_seconds": window,
                "max_samples": maximum,
            }
        except Exception:
            log.exception("provider health write failed; continuing without health statistics")
            return None

    async def clear_health(self, provider: str) -> None:
        """Start a fresh rolling window after recovery or an operator reset."""
        try:
            await self.client.delete(f"shg:health:samples:{provider}")
        except Exception:
            log.exception("provider health clear failed")

    async def health_snapshot(
        self,
        provider: str,
        *,
        window_seconds: float | None = None,
        max_samples: int | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        window = float(window_seconds or settings.health_window_seconds)
        maximum = int(max_samples or settings.health_max_samples)
        try:
            raw = await self.client.lrange(f"shg:health:samples:{provider}", 0, max(0, maximum - 1))
        except Exception:
            log.exception("provider health read failed; reporting an unavailable snapshot")
            snapshot = _empty_health(window)
            snapshot.update({"provider": provider, "redis_available": False})
            return snapshot
        snapshot = _normalize_samples(raw, window_seconds=window)
        snapshot["provider"] = provider
        return snapshot

    async def health_snapshots(
        self,
        providers: list[str],
        *,
        windows: dict[str, float | None] | None = None,
        max_samples: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not providers:
            return {}
        settings = get_settings()
        maximum = int(max_samples or settings.health_max_samples)
        windows = windows or {}
        try:
            async with self.client.pipeline(transaction=False) as pipe:
                for provider in providers:
                    pipe.lrange(f"shg:health:samples:{provider}", 0, max(0, maximum - 1))
                results = await pipe.execute()
        except Exception:
            log.exception("provider health bulk read failed; reporting unavailable snapshots")
            return {
                provider: {
                    **_empty_health(float(windows.get(provider) or settings.health_window_seconds)),
                    "provider": provider,
                    "redis_available": False,
                }
                for provider in providers
            }
        snapshots: dict[str, dict[str, Any]] = {}
        for provider, raw in zip(providers, results, strict=True):
            snapshot = _normalize_samples(
                raw or [],
                window_seconds=float(windows.get(provider) or settings.health_window_seconds),
            )
            snapshot["provider"] = provider
            snapshots[provider] = snapshot
        return snapshots


def _empty_health(window_seconds: float) -> dict[str, Any]:
    settings = get_settings()
    return {
        "successes": 0,
        "failures": 0,
        "timeouts": 0,
        "rate_limits": 0,
        "consecutive_failures": 0,
        "success_rate": 1.0,
        "error_rate": 0.0,
        "ewma_latency_ms": 0.0,
        "p50_ms": 0.0,
        "p95_ms": 0.0,
        "p99_ms": 0.0,
        "sample_count": 0,
        "sufficient_samples": False,
        "min_samples": settings.health_min_samples,
        "window_seconds": window_seconds,
        "max_samples": settings.health_max_samples,
        "error_classes": {},
        "last_success_at": None,
        "last_failure_at": None,
        "last_error_class": None,
        "redis_available": True,
    }


def _normalize_samples(raw: list[Any], *, window_seconds: float) -> dict[str, Any]:
    settings = get_settings()
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - int(window_seconds * 1000)
    samples: list[dict[str, Any]] = []
    for item in raw:
        try:
            decoded = json.loads(item) if isinstance(item, str | bytes) else item
            if not isinstance(decoded, dict):
                continue
            ts = float(decoded.get("ts", 0))
            if ts < cutoff or ts > now_ms + 60_000:
                continue
            samples.append(
                {
                    "ts": ts,
                    "ok": bool(decoded.get("ok")),
                    "latency_ms": max(0.0, float(decoded.get("latency_ms", 0.0))),
                    "error_class": str(decoded.get("error_class") or "") or None,
                }
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    # Redis returned newest first. Chronological order is needed for a stable EWMA;
    # newest-first order is needed for consecutive failures and timestamps.
    chronological = list(reversed(samples))
    latencies = [sample["latency_ms"] for sample in chronological]
    successes = sum(1 for sample in chronological if sample["ok"])
    failures = len(chronological) - successes
    attempts = len(chronological)
    consecutive = 0
    consecutive_open = True
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_error_class: str | None = None
    for sample in samples:
        if consecutive_open:
            if sample["ok"]:
                consecutive_open = False
            else:
                consecutive += 1
        if sample["ok"]:
            last_success_at = last_success_at or _iso_from_ms(sample["ts"])
        else:
            last_failure_at = last_failure_at or _iso_from_ms(sample["ts"])
            last_error_class = last_error_class or sample["error_class"]
    error_classes = Counter(
        sample["error_class"] or "unknown" for sample in chronological if not sample["ok"]
    )
    ewma = 0.0
    alpha = float(settings.health_ewma_alpha)
    for sample in chronological:
        ewma = sample["latency_ms"] if ewma == 0.0 else alpha * sample["latency_ms"] + (1.0 - alpha) * ewma
    successes_count = successes
    return {
        "successes": successes_count,
        "failures": failures,
        "timeouts": int(error_classes.get("timeout", 0)),
        "rate_limits": int(error_classes.get("rate_limit", 0)),
        "consecutive_failures": consecutive,
        "success_rate": round(successes / attempts, 4) if attempts else 1.0,
        "error_rate": round(failures / attempts, 4) if attempts else 0.0,
        "ewma_latency_ms": round(ewma, 2),
        "p50_ms": round(percentile(latencies, 0.50), 2),
        "p95_ms": round(percentile(latencies, 0.95), 2),
        "p99_ms": round(percentile(latencies, 0.99), 2),
        "sample_count": attempts,
        "sufficient_samples": attempts >= int(settings.health_min_samples),
        "min_samples": int(settings.health_min_samples),
        "window_seconds": window_seconds,
        "max_samples": int(settings.health_max_samples),
        "error_classes": dict(sorted(error_classes.items())),
        "last_success_at": last_success_at,
        "last_failure_at": last_failure_at,
        "last_error_class": last_error_class,
        "redis_available": True,
    }


def _iso_from_ms(value: float) -> str:
    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()


_STORE: StateStore | None = None


def get_store() -> StateStore:
    global _STORE
    if _STORE is None:
        _STORE = StateStore.from_settings()
    return _STORE


def set_store(store: StateStore | None) -> None:
    global _STORE
    _STORE = store
