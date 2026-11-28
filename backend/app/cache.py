"""Exact-match response cache with strict tenant and parameter isolation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings
from app.redis_state import StateStore, get_store
from app.schemas import ChatCompletionRequest

CACHE_PREFIX = "shg:cache"


@dataclass(frozen=True, slots=True)
class CacheHit:
    entry: dict[str, Any]
    key: str


def cache_key(tenant_id: str, request: ChatCompletionRequest) -> str:
    payload = json.dumps(
        {"tenant": tenant_id, **request.cache_key_payload()},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{CACHE_PREFIX}:{digest}"


def eligibility(request: ChatCompletionRequest, *, tenant_cache_enabled: bool) -> tuple[bool, str]:
    settings = get_settings()
    if not settings.cache_enabled:
        return False, "gateway_cache_disabled"
    if not tenant_cache_enabled:
        return False, "tenant_cache_disabled"
    if request.cache is False:
        return False, "request_opt_out"
    if request.stream:
        return False, "streaming"
    if request.deferred:
        return False, "deferred"
    if request.temperature not in (None, 0, 0.0):
        return False, "non_zero_temperature"
    if request.tools:
        return False, "tools_may_have_side_effects"
    if request.seed is None and request.temperature is None:
        # temperature omitted: provider defaults are usually > 0, so caching would be unsafe.
        return False, "temperature_unspecified"
    payload_size = len(json.dumps(request.cache_key_payload(), default=str).encode("utf-8"))
    if payload_size > settings.cache_max_payload_bytes:
        return False, "payload_too_large"
    return True, "eligible"


class ResponseCache:
    def __init__(self, store: StateStore | None = None) -> None:
        self.store = store or get_store()

    async def get(self, tenant_id: str, request: ChatCompletionRequest) -> CacheHit | None:
        key = cache_key(tenant_id, request)
        entry = await self.store.cache_get(key)
        if not entry:
            return None
        if entry.get("tenant_id") != tenant_id:
            return None
        return CacheHit(entry=entry, key=key)

    async def put(
        self,
        tenant_id: str,
        request: ChatCompletionRequest,
        *,
        content: str,
        provider: str,
        model: str,
        finish_reason: str,
        tool_calls: list[dict[str, Any]] | None,
        usage: dict[str, Any],
        cost_usd: float,
        cost_source: str,
    ) -> str:
        settings = get_settings()
        key = cache_key(tenant_id, request)
        entry = {
            "tenant_id": tenant_id,
            "content": content,
            "provider": provider,
            "model": model,
            "finish_reason": finish_reason,
            "tool_calls": tool_calls,
            "usage": usage,
            "cost_usd": cost_usd,
            "cost_source": cost_source,
            "created_at": datetime.now(UTC).isoformat(),
        }
        await self.store.cache_set(key, entry, settings.cache_ttl_seconds)
        return key

    async def invalidate(self, tenant_id: str, request: ChatCompletionRequest) -> None:
        await self.store.cache_delete(cache_key(tenant_id, request))
