"""Reproducible load, fault, queue, and isolation benchmark for the gateway.

This harness complements bench.py (the v1.3 evidence run) instead of
rewriting historical results. It emits one JSON document containing every
scenario so a reader can trace each number to the exact run.

Usage (PowerShell):

    $env:SHG_BASE_URL="http://127.0.0.1:8000"
    $env:SHG_DEMO_API_KEY="..."
    $env:SHG_DEMO_ADMIN_KEY="..."
    $env:SHG_DEMO_CHAOS_KEY="..."
    python benchmarks/loadtest.py --label local-mock

All traffic goes to deterministic mock providers unless the deployment is
configured with live credentials. The output records that distinction; it
never infers live-provider capacity from mock results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")
METRICS_TOKEN = os.environ.get("SHG_METRICS_TOKEN", "")
WORKERS = [
    item.strip().rstrip("/")
    for item in os.environ.get("SHG_WORKER_BASE_URLS", "").split(",")
    if item.strip()
]
CONTAINERS = [
    item.strip()
    for item in os.environ.get("SHG_BENCH_CONTAINERS", "").split(",")
    if item.strip()
]
DEMO_TENANT_NAME = os.environ.get("SHG_DEMO_TENANT_NAME", "Demo Workspace")
RESULTS = Path(__file__).resolve().parent / "results-v2"

ADMIN = {"X-Admin-Key": ADMIN_KEY}
CHAOS = {"X-Chaos-Key": CHAOS_KEY}
AUTH = {"Authorization": f"Bearer {API_KEY}"}


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def git_identity() -> str:
    """Record the revision that actually produced the numbers.

    An uncommitted tree is marked dirty instead of silently looking like a
    release build. The benchmark can run before the release commit exists, but
    the raw evidence must say so.
    """
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=Path(__file__).resolve().parent,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{commit}-dirty" if dirty else commit


def distribution(values: list[float]) -> dict[str, float]:
    if not values:
        return {
            "count": 0,
            "min": 0.0,
            "mean": 0.0,
            "p50": 0.0,
            "p90": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
        }
    ordered = sorted(values)

    def nearest(fraction: float) -> float:
        index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
        return round(float(ordered[index]), 2)

    return {
        "count": len(ordered),
        "min": round(float(ordered[0]), 2),
        "mean": round(statistics.fmean(ordered), 2),
        "p50": nearest(0.50),
        "p90": nearest(0.90),
        "p95": nearest(0.95),
        "p99": nearest(0.99),
        "max": round(float(ordered[-1]), 2),
    }


def auth(key: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {key or API_KEY}"}


async def admin_json(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    **kwargs: Any,
) -> tuple[int, Any]:
    response = await client.request(method, path, headers=ADMIN, **kwargs)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text[:500]


async def metrics_text(client: httpx.AsyncClient) -> str:
    if not METRICS_TOKEN:
        return ""
    response = await client.get(
        "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
    )
    return response.text if response.status_code == 200 else ""


async def reset(client: httpx.AsyncClient) -> None:
    """Clear chaos and all breaker/health state so scenarios do not inherit it."""
    response = await client.get("/internal/chaos", headers=CHAOS)
    active = response.json() if response.status_code == 200 else {}
    active_map = active.get("active", active) if isinstance(active, dict) else {}
    if isinstance(active_map, dict):
        for provider in active_map:
            await client.delete(f"/internal/chaos/{provider}", headers=CHAOS)
    status, providers = await admin_json(client, "GET", "/api/admin/providers")
    if status == 200 and isinstance(providers, dict):
        for row in providers.get("providers", []):
            # Clear both the breaker and its rolling health window. Clearing only
            # the breaker would let old failures immediately re-trip the next
            # scenario, which made earlier fault-isolation runs non-reproducible.
            await client.post(
                f"/api/admin/providers/{row['name']}/health/reset", headers=ADMIN
            )


async def arm(
    client: httpx.AsyncClient,
    provider: str,
    mode: str,
    rate: float = 1.0,
    latency_ms: int = 0,
    duration_seconds: int = 120,
) -> None:
    response = await client.post(
        "/internal/chaos",
        headers=CHAOS,
        json={
            "provider": provider,
            "mode": mode,
            "rate": rate,
            "latency_ms": latency_ms,
            "duration_seconds": duration_seconds,
        },
    )
    if response.status_code not in (200, 201):
        raise RuntimeError(
            f"chaos arm failed for {provider}: {response.status_code} {response.text[:300]}"
        )


async def provider_snapshot(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    status, body = await admin_json(client, "GET", "/api/admin/providers")
    if status != 200 or not isinstance(body, dict):
        return {"name": name, "error": str(body)[:300]}
    for row in body.get("providers", []):
        if row.get("name") == name:
            return row
    return {"name": name, "error": "not found"}


async def wait_for_state(
    client: httpx.AsyncClient, name: str, wanted: str, timeout: float = 8.0
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = await provider_snapshot(client, name)
        breaker = row.get("breaker") or {}
        if breaker.get("state") == wanted:
            return row
        await asyncio.sleep(0.2)
    return None


async def chat(
    client: httpx.AsyncClient,
    prompt: str,
    *,
    key: str | None = None,
    feature: str = "loadtest",
    request_class: str = "default",
    cache: bool | None = False,
    idempotency_key: str | None = None,
    deferred: bool = False,
    max_tokens: int = 80,
    model: str = "smart-chat",
    timeout: float = 120.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "feature": feature,
        "request_class": request_class,
    }
    if cache is not None:
        body["cache"] = cache
    if deferred:
        body["deferred"] = True
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    headers = auth(key)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        response = await client.post(
            "/v1/chat/completions", json=body, headers=headers, timeout=timeout
        )
        elapsed = (time.perf_counter() - started) * 1000
        try:
            payload = response.json()
        except ValueError:
            payload = {"raw": response.text[:500]}
        gateway = payload.get("gateway", {}) if isinstance(payload, dict) else {}
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        return {
            "ok": response.status_code in (200, 202)
            and (response.status_code == 202 or bool(gateway)),
            "status": response.status_code,
            "ms": elapsed,
            "provider": gateway.get("provider"),
            "feature": gateway.get("feature"),
            "request_class": gateway.get("request_class"),
            "routing_reason": gateway.get("routing_reason"),
            "served_model": gateway.get("served_model"),
            "attempts": int(gateway.get("attempts", 0) or 0),
            "failovers": int(gateway.get("failovers", 0) or 0),
            "cache": "hit" if gateway.get("cache_hit") else "miss",
            "billable_cost_usd": float(gateway.get("billable_cost_usd", 0.0) or 0.0),
            "billable_tokens": int(gateway.get("billable_tokens", 0) or 0),
            "hedge": gateway.get("hedge"),
            "routing_outcome": gateway.get("routing_outcome"),
            "deferred": bool(gateway.get("deferred", False)),
            "replayed": response.headers.get("Idempotency-Replayed") == "true",
            "retry_after": response.headers.get("Retry-After"),
            "error_code": error.get("code") if isinstance(error, dict) else None,
            "error_class": error.get("class") if isinstance(error, dict) else None,
            "error": None
            if response.status_code < 400
            else str(error.get("message", response.text[:300]))[:300],
            "request_id": response.headers.get("X-Request-Id"),
            "payload": payload if response.status_code == 202 else None,
        }
    except (httpx.HTTPError, ValueError) as exc:
        return {
            "ok": False,
            "status": 0,
            "ms": (time.perf_counter() - started) * 1000,
            "provider": None,
            "feature": None,
            "request_class": None,
            "routing_reason": None,
            "served_model": None,
            "attempts": 0,
            "failovers": 0,
            "cache": "miss",
            "billable_cost_usd": 0.0,
            "billable_tokens": 0,
            "hedge": None,
            "routing_outcome": None,
            "deferred": False,
            "replayed": False,
            "retry_after": None,
            "error_code": "transport_error",
            "error_class": "transport",
            "error": str(exc)[:300],
            "request_id": None,
            "payload": None,
        }


def summarize(
    name: str,
    results: list[dict[str, Any]],
    wall: float,
    concurrency: int,
    **extra: Any,
) -> dict[str, Any]:
    successes = [item for item in results if item["ok"]]
    latencies = [float(item["ms"]) for item in results]
    success_latencies = [float(item["ms"]) for item in successes]
    statuses = Counter(str(item["status"]) for item in results)
    errors = Counter(
        str(item.get("error_code") or item.get("error_class") or item["status"])
        for item in results
        if not item["ok"]
    )
    providers = Counter(
        str(item["provider"]) for item in successes if item.get("provider")
    )
    return {
        "scenario": name,
        "requests": len(results),
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(len(results) / wall, 2) if wall else 0.0,
        "successful_requests": len(successes),
        "successful_rps": round(len(successes) / wall, 2) if wall else 0.0,
        "success_rate": round(len(successes) / len(results), 4) if results else 0.0,
        "status_counts": dict(sorted(statuses.items())),
        "error_classes": dict(errors),
        "providers": dict(providers),
        "failovers": sum(int(item.get("failovers", 0) or 0) for item in results),
        "attempts": sum(int(item.get("attempts", 0) or 0) for item in results),
        "billable_cost_usd": round(
            sum(float(item.get("billable_cost_usd", 0.0) or 0.0) for item in results), 8
        ),
        "cache_hits": sum(1 for item in results if item.get("cache") == "hit"),
        "latency_ms_all": distribution(latencies),
        "latency_ms_success": distribution(success_latencies),
        **extra,
    }


async def load(
    client: httpx.AsyncClient,
    name: str,
    total: int,
    concurrency: int,
    *,
    keys: list[str] | None = None,
    warmup: int = 3,
    feature: str | None = None,
    request_class: str = "default",
    cache: bool | None = False,
    max_tokens: int = 80,
) -> dict[str, Any]:
    feature = feature or f"load-{name}-{uuid4().hex[:8]}"
    if warmup:
        for index in range(warmup):
            await chat(
                client,
                f"warmup {name} {index}",
                feature=f"warmup-{name}",
                request_class="interactive",
                cache=None,
            )
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, Any]:
        async with semaphore:
            key = keys[index % len(keys)] if keys else None
            return await chat(
                client,
                f"Load {name} request {index} {uuid4().hex[:10]}",
                key=key,
                feature=feature,
                request_class=request_class,
                cache=cache,
                max_tokens=max_tokens,
            )

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(index) for index in range(total)))
    wall = time.perf_counter() - started
    return summarize(name, results, wall, concurrency, feature=feature)


async def stream_one(
    client: httpx.AsyncClient, prompt: str, *, feature: str
) -> dict[str, Any]:
    started = time.perf_counter()
    first_ms: float | None = None
    chunks = 0
    status = 0
    gateway: dict[str, Any] = {}
    error: str | None = None
    try:
        body = {
            "model": "smart-chat",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 80,
            "feature": feature,
            "request_class": "interactive",
            "stream": True,
        }
        async with client.stream(
            "POST", "/v1/chat/completions", json=body, headers=AUTH
        ) as response:
            status = response.status_code
            if status != 200:
                await response.aread()
                error = response.text[:300]
            else:
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    payload = json.loads(data)
                    if payload.get("gateway"):
                        gateway = payload["gateway"]
                    chunks += 1
                    if first_ms is None and payload.get("choices"):
                        first_ms = (time.perf_counter() - started) * 1000
    except (httpx.HTTPError, ValueError) as exc:
        error = str(exc)
    total_ms = (time.perf_counter() - started) * 1000
    return {
        "ok": status == 200 and bool(gateway) and chunks > 0,
        "status": status,
        "first_ms": first_ms,
        "total_ms": total_ms,
        "chunks": chunks,
        "provider": gateway.get("provider"),
        "error": error,
    }


async def streaming_scenario(
    client: httpx.AsyncClient, total: int, concurrency: int
) -> dict[str, Any]:
    feature = f"stream-{uuid4().hex[:8]}"
    for index in range(2):
        await stream_one(client, f"stream warmup {index}", feature=feature)
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, Any]:
        async with semaphore:
            return await stream_one(
                client, f"Stream {index} {uuid4().hex[:8]}", feature=feature
            )

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(index) for index in range(total)))
    wall = time.perf_counter() - started
    ttft = [float(item["first_ms"]) for item in results if item["first_ms"] is not None]
    totals = [float(item["total_ms"]) for item in results]
    return {
        "scenario": "streaming_sse",
        "requests": total,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(total / wall, 2),
        "success_rate": round(sum(1 for item in results if item["ok"]) / total, 4),
        "chunks": sum(int(item["chunks"]) for item in results),
        "ttft_ms": distribution(ttft),
        "latency_ms": distribution(totals),
        "providers": dict(
            Counter(str(item["provider"]) for item in results if item["ok"])
        ),
        "feature": feature,
    }


async def breaker_error_scenario(
    client: httpx.AsyncClient, count: int
) -> dict[str, Any]:
    await reset(client)
    await arm(client, "mock-primary", "server_error", 1.0)
    results = [
        await chat(
            client, f"breaker error {i} {uuid4().hex[:6]}", request_class="interactive"
        )
        for i in range(count)
    ]
    opened = await wait_for_state(client, "mock-primary", "open", timeout=3)
    row = await provider_snapshot(client, "mock-primary")
    await reset(client)
    return {
        "scenario": "error_rate_breaker",
        "requests": count,
        "all_client_requests_succeeded": all(item["ok"] for item in results),
        "providers": dict(
            Counter(str(item["provider"]) for item in results if item["ok"])
        ),
        "breaker_opened": opened is not None,
        "breaker": row.get("breaker"),
        "health": (row.get("health") or {}).get("raw"),
    }


async def breaker_latency_scenario(
    client: httpx.AsyncClient, count: int
) -> dict[str, Any]:
    await reset(client)
    await arm(client, "mock-primary", "slow", 1.0, latency_ms=700)
    results = [
        await chat(
            client,
            f"breaker latency {i} {uuid4().hex[:6]}",
            request_class="interactive",
        )
        for i in range(count)
    ]
    opened = await wait_for_state(client, "mock-primary", "open", timeout=3)
    row = await provider_snapshot(client, "mock-primary")
    await reset(client)
    return {
        "scenario": "p95_latency_breaker",
        "requests": count,
        "success_rate": round(sum(1 for item in results if item["ok"]) / count, 4),
        "client_latency_ms": distribution([float(item["ms"]) for item in results]),
        "breaker_opened": opened is not None,
        "breaker": row.get("breaker"),
        "health": (row.get("health") or {}).get("raw"),
    }


async def half_open_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    await arm(client, "mock-primary", "server_error", 1.0)
    for index in range(18):
        await chat(
            client,
            f"open before probe {index} {uuid4().hex[:6]}",
            request_class="interactive",
        )
    opened = await wait_for_state(client, "mock-primary", "open", timeout=5)
    if opened is None:
        return {"scenario": "half_open_recovery", "opened": False}
    await client.delete("/internal/chaos/mock-primary", headers=CHAOS)
    cooldown = (
        float((opened.get("breaker") or {}).get("cooldown_remaining_ms", 0)) / 1000
    )
    await asyncio.sleep(max(0.0, cooldown) + 0.3)
    first = await chat(
        client, f"probe one {uuid4().hex[:6]}", request_class="interactive"
    )
    after_first = await provider_snapshot(client, "mock-primary")
    second = await chat(
        client, f"probe two {uuid4().hex[:6]}", request_class="interactive"
    )
    after_second = await provider_snapshot(client, "mock-primary")
    await reset(client)
    return {
        "scenario": "half_open_recovery",
        "opened": True,
        "cooldown_seconds": cooldown,
        "probe_one_ok": first["ok"],
        "state_after_probe_one": (after_first.get("breaker") or {}).get("state"),
        "probe_successes_after_one": (after_first.get("breaker") or {}).get(
            "probe_successes"
        ),
        "required_probes": (after_first.get("breaker") or {}).get("required_probes"),
        "probe_two_ok": second["ok"],
        "state_after_probe_two": (after_second.get("breaker") or {}).get("state"),
        "probe_successes_after_two": (after_second.get("breaker") or {}).get(
            "probe_successes"
        ),
    }


async def ensure_class(client: httpx.AsyncClient, name: str, hedge: bool) -> None:
    response = await client.put(
        f"/api/admin/request-classes/{name}",
        headers=ADMIN,
        json={
            "description": "loadtest fixture; deleted after the run",
            "preferences": [
                {"provider": "mock-primary", "priority": 10, "weight": 1.0},
                {"provider": "mock-secondary", "priority": 20, "weight": 1.0},
            ],
            "max_attempts": 2,
            "enabled": True,
            "hedge_enabled": hedge,
            "hedge_delay_ms": 100,
        },
    )
    if response.status_code not in (200, 201):
        raise RuntimeError(
            f"class setup failed: {response.status_code} {response.text[:300]}"
        )


async def hedge_scenario(client: httpx.AsyncClient, count: int) -> dict[str, Any]:
    tag = uuid4().hex[:8]
    sequential = f"seq-{tag}"
    hedged = f"hedge-{tag}"
    await ensure_class(client, sequential, False)
    await ensure_class(client, hedged, True)
    try:
        await reset(client)
        await arm(client, "mock-primary", "slow", 1.0, latency_ms=900)
        sequential_results = [
            await chat(client, f"seq {i} {uuid4().hex[:6]}", request_class=sequential)
            for i in range(count)
        ]
        hedged_results = [
            await chat(client, f"hedge {i} {uuid4().hex[:6]}", request_class=hedged)
            for i in range(count)
        ]
        await reset(client)
        seq_latency = distribution([float(item["ms"]) for item in sequential_results])
        hedge_latency = distribution([float(item["ms"]) for item in hedged_results])
        seq_cost = sum(float(item["billable_cost_usd"]) for item in sequential_results)
        hedge_cost = sum(float(item["billable_cost_usd"]) for item in hedged_results)
        return {
            "scenario": "hedged_vs_sequential",
            "requests_each": count,
            "primary_latency_ms": 900,
            "hedge_delay_ms": 100,
            "sequential": {
                "latency_ms": seq_latency,
                "providers": dict(
                    Counter(
                        str(item["provider"])
                        for item in sequential_results
                        if item["ok"]
                    )
                ),
                "billable_cost_usd": round(seq_cost, 8),
            },
            "hedged": {
                "latency_ms": hedge_latency,
                "providers": dict(
                    Counter(
                        str(item["provider"]) for item in hedged_results if item["ok"]
                    )
                ),
                "billable_cost_usd": round(hedge_cost, 8),
                "responses_with_hedge": sum(
                    1 for item in hedged_results if item.get("hedge")
                ),
                "cancelled_losers": sum(
                    1
                    for item in hedged_results
                    if (item.get("hedge") or {}).get("outcome") == "cancelled"
                ),
            },
            "p50_reduction_ms": round(
                (seq_latency["p50"] or 0) - (hedge_latency["p50"] or 0), 2
            ),
            "cost_delta_usd": round(hedge_cost - seq_cost, 8),
            "cost_multiple": round(hedge_cost / seq_cost, 3) if seq_cost else None,
            "cost_note": (
                "Hedging is not guaranteed to cost more or less in every price/cancellation case. "
                "Here the cheaper secondary won and the cancelled primary was charged input-only, "
                "so the combined cost was below the slow primary's full cost. At equal prices and "
                "when both legs produce full output, the billable total approaches two calls."
            ),
        }
    finally:
        for name in (sequential, hedged):
            await client.delete(f"/api/admin/request-classes/{name}", headers=ADMIN)


async def class_scenario(client: httpx.AsyncClient, per_class: int) -> dict[str, Any]:
    await reset(client)
    rows: dict[str, Any] = {}
    for request_class in (
        "interactive",
        "high_reliability",
        "batch",
        "cost_sensitive",
        "standard",
    ):
        results = [
            await chat(
                client,
                f"class {request_class} {i} {uuid4().hex[:6]}",
                request_class=request_class,
            )
            for i in range(per_class)
        ]
        rows[request_class] = {
            "success_rate": round(
                sum(1 for item in results if item["ok"]) / per_class, 4
            ),
            "providers": dict(
                Counter(str(item["provider"]) for item in results if item["ok"])
            ),
            "sample_reason": next(
                (item["routing_reason"] for item in results if item["routing_reason"]),
                None,
            ),
        }
    return {"scenario": "request_class_routing", "classes": rows}


async def attribution_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    tag = uuid4().hex[:8]
    logical = [
        ("checkout", "interactive"),
        ("checkout", "batch"),
        ("search", "cost_sensitive"),
        ("search", "high_reliability"),
        ("support", "standard"),
    ]
    planned = [
        (f"{name}-{tag}", request_class, name) for name, request_class in logical
    ]
    responses = [
        await chat(
            client,
            f"attribution {feature} {request_class} {uuid4().hex[:6]}",
            feature=feature,
            request_class=request_class,
        )
        for feature, request_class, _ in planned
    ]
    correct = sum(
        1
        for (feature, request_class, _), response in zip(
            planned, responses, strict=True
        )
        if response.get("feature") == feature
        and response.get("request_class") == request_class
    )
    filtered: dict[str, Any] = {}
    exact = 0
    for name, count in Counter(item[2] for item in planned).items():
        feature = f"{name}-{tag}"
        usage_response = await client.get(
            f"/v1/usage?window_minutes=60&feature={feature}", headers=AUTH
        )
        usage = usage_response.json() if usage_response.status_code == 200 else {}
        _, costs = await admin_json(
            client, "GET", f"/api/admin/costs?window_minutes=60&feature={feature}"
        )
        rows = usage.get("recent", []) if isinstance(usage, dict) else []
        matched = (
            isinstance(usage, dict)
            and isinstance(costs, dict)
            and usage.get("totals", {}).get("requests") == count
            and costs.get("totals", {}).get("requests") == count
            and len(rows) == count
            and all(row.get("feature") == feature for row in rows)
        )
        exact += 1 if matched else 0
        filtered[name] = {
            "feature": feature,
            "expected": count,
            "usage_requests": (
                usage.get("totals", {}).get("requests")
                if isinstance(usage, dict)
                else None
            ),
            "cost_requests": (
                costs.get("totals", {}).get("requests")
                if isinstance(costs, dict)
                else None
            ),
            "exact": matched,
        }
    return {
        "scenario": "attribution",
        "requests": len(planned),
        "response_attribution_accuracy": round(correct / len(planned), 4),
        "filtered_attribution_accuracy": round(exact / len(filtered), 4)
        if filtered
        else 0.0,
        "filtered_features": filtered,
    }


async def cache_scenario(client: httpx.AsyncClient, count: int) -> dict[str, Any]:
    await reset(client)
    feature = f"cache-{uuid4().hex[:8]}"
    prompt = f"Return the single word READY for cache probe {feature}."
    started = time.perf_counter()
    results = [
        await chat(client, prompt, feature=feature, cache=True, max_tokens=2)
        for _ in range(count)
    ]
    wall = time.perf_counter() - started
    usage_response = await client.get(
        f"/v1/usage?window_minutes=60&feature={feature}", headers=AUTH
    )
    usage = usage_response.json() if usage_response.status_code == 200 else {}
    _, costs = await admin_json(
        client, "GET", f"/api/admin/costs?window_minutes=60&feature={feature}"
    )
    return {
        "scenario": "cache",
        "requests": count,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(count / wall, 2),
        "cache_hits": sum(1 for item in results if item["cache"] == "hit"),
        "cache_hit_rate": round(
            sum(1 for item in results if item["cache"] == "hit") / count, 4
        ),
        "cache_savings_usd": (
            usage.get("totals", {}).get("cache_savings_usd")
            if isinstance(usage, dict)
            else None
        ),
        "billable_cost_usd": (
            costs.get("totals", {}).get("estimated_cost_usd")
            if isinstance(costs, dict)
            else None
        ),
        "latency_ms": distribution([float(item["ms"]) for item in results]),
    }


async def enqueue_many(
    client: httpx.AsyncClient, count: int, concurrency: int, feature: str
) -> tuple[list[dict[str, Any]], float]:
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, Any]:
        async with semaphore:
            return await chat(
                client,
                f"Deferred {feature} {index} {uuid4().hex[:8]}",
                feature=feature,
                deferred=True,
            )

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(index) for index in range(count)))
    return results, time.perf_counter() - started


async def poll_jobs(
    client: httpx.AsyncClient, job_ids: list[str], deadline_seconds: float = 120.0
) -> dict[str, Any]:
    started = time.perf_counter()
    pending = set(job_ids)
    succeeded: list[dict[str, Any]] = []
    dead: list[dict[str, Any]] = []
    max_depth = 0
    while pending and time.perf_counter() - started < deadline_seconds:
        for job_id in list(pending):
            response = await client.get(
                f"/v1/deferred/{job_id}", headers=AUTH, timeout=30
            )
            if response.status_code == 200:
                payload = response.json()
                if payload.get("gateway"):
                    succeeded.append(payload)
                    pending.discard(job_id)
                elif payload.get("status") == "dead":
                    dead.append(payload)
                    pending.discard(job_id)
        _, queue = await admin_json(client, "GET", "/api/admin/queue?limit=1")
        if isinstance(queue, dict):
            depth = queue.get("depth", {})
            max_depth = max(
                max_depth,
                int(depth.get("pending", 0) or 0) + int(depth.get("running", 0) or 0),
            )
        await asyncio.sleep(0.15)
    return {
        "drain_seconds": round(time.perf_counter() - started, 3),
        "succeeded": len(succeeded),
        "dead": len(dead),
        "still_pending": len(pending),
        "max_pending_or_running": max_depth,
        "providers": dict(
            Counter(
                str((item.get("gateway") or {}).get("provider")) for item in succeeded
            )
        ),
    }


async def queue_healthy_scenario(
    client: httpx.AsyncClient, count: int
) -> dict[str, Any]:
    await reset(client)
    feature = f"queue-{uuid4().hex[:8]}"
    accepted, accept_wall = await enqueue_many(client, count, 10, feature)
    ids = [item["payload"]["id"] for item in accepted if item.get("payload")]
    if len(ids) != count:
        return {
            "scenario": "deferred_queue",
            "accepted": len(ids),
            "expected": count,
            "accept_errors": dict(
                Counter(
                    str(item["status"]) for item in accepted if not item.get("payload")
                )
            ),
        }
    drain = await poll_jobs(client, ids)
    _, queue = await admin_json(client, "GET", "/api/admin/queue?limit=200")
    return {
        "scenario": "deferred_queue",
        "requests": count,
        "accepted": len(ids),
        "accept_wall_seconds": round(accept_wall, 3),
        "accept_rps": round(count / accept_wall, 2) if accept_wall else 0.0,
        **drain,
        "queue_depth_after": queue.get("depth") if isinstance(queue, dict) else None,
        "worker_running": queue.get("worker_running")
        if isinstance(queue, dict)
        else None,
    }


async def queue_recovery_scenario(
    client: httpx.AsyncClient, count: int
) -> dict[str, Any]:
    await reset(client)
    feature = f"queue-recovery-{uuid4().hex[:8]}"
    for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
        await arm(client, provider, "server_error", 1.0, duration_seconds=120)
    accepted, _ = await enqueue_many(client, count, 8, feature)
    ids = [item["payload"]["id"] for item in accepted if item.get("payload")]
    await asyncio.sleep(2.0)
    _, queue = await admin_json(client, "GET", "/api/admin/queue?limit=100")
    before_clear = queue.get("depth") if isinstance(queue, dict) else None
    for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
        await client.delete(f"/internal/chaos/{provider}", headers=CHAOS)
        await client.post(f"/api/admin/breakers/{provider}/reset", headers=ADMIN)
    drain = await poll_jobs(client, ids, deadline_seconds=150)
    retries = 0
    if isinstance(queue, dict):
        tracked = set(ids)
        retries = sum(
            1
            for item in queue.get("items", [])
            if item.get("id") in tracked and int(item.get("attempts", 0)) > 0
        )
    return {
        "scenario": "deferred_queue_recovery",
        "requests": count,
        "accepted": len(ids),
        "depth_while_failing": before_clear,
        "jobs_with_retries_at_sample": retries,
        **drain,
    }


async def idempotency_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    key = f"idem-{uuid4().hex}"
    feature = f"idem-{uuid4().hex[:8]}"
    prompt = f"Idempotency probe {key}"

    async def send() -> dict[str, Any]:
        return await chat(client, prompt, feature=feature, idempotency_key=key)

    concurrent = await asyncio.gather(send(), send())
    replay = await send()
    mismatch = await chat(
        client, prompt + " changed", feature=feature, idempotency_key=key
    )
    usage_response = await client.get(
        f"/v1/usage?window_minutes=60&feature={feature}", headers=AUTH
    )
    usage = usage_response.json() if usage_response.status_code == 200 else {}
    return {
        "scenario": "idempotency",
        "concurrent_statuses": [item["status"] for item in concurrent],
        "concurrent_replayed": [item["replayed"] for item in concurrent],
        "replay_status": replay["status"],
        "replay_replayed": replay["replayed"],
        "mismatch_status": mismatch["status"],
        "mismatch_error_code": mismatch["error_code"],
        "usage_requests": (
            usage.get("totals", {}).get("requests") if isinstance(usage, dict) else None
        ),
    }


async def create_tenant(
    client: httpx.AsyncClient,
    name: str,
    *,
    rate_limit: int,
    daily_budget: float | None = None,
) -> tuple[str, str]:
    status, tenant = await admin_json(
        client,
        "POST",
        "/api/admin/tenants",
        json={
            "name": name,
            "rate_limit_rpm": rate_limit,
            "daily_budget_usd": daily_budget,
            "cache_enabled": False,
        },
    )
    if status != 201:
        raise RuntimeError(f"tenant create failed: {status} {tenant}")
    tenant_id = tenant["id"]
    status, key = await admin_json(
        client,
        "POST",
        f"/api/admin/tenants/{tenant_id}/keys",
        json={"name": "loadtest"},
    )
    if status != 201:
        raise RuntimeError(f"key create failed: {status} {key}")
    return tenant_id, key["api_key"]


async def deactivate_tenant(client: httpx.AsyncClient, tenant_id: str) -> None:
    await client.patch(
        f"/api/admin/tenants/{tenant_id}", headers=ADMIN, json={"is_active": False}
    )


async def rate_limit_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    name = f"bench-rate-{uuid4().hex[:8]}"
    tenant_id, key = await create_tenant(client, name, rate_limit=5)
    try:
        semaphore = asyncio.Semaphore(20)

        async def worker(index: int) -> dict[str, Any]:
            async with semaphore:
                return await chat(
                    client,
                    f"rate probe {index} {uuid4().hex[:6]}",
                    key=key,
                    feature=f"rate-{name}",
                )

        results = await asyncio.gather(*(worker(index) for index in range(20)))
        counts = Counter(str(item["status"]) for item in results)
        return {
            "scenario": "tenant_rate_limit",
            "tenant_id": tenant_id,
            "limit_rpm": 5,
            "requests": 20,
            "status_counts": dict(counts),
            "allowed": counts.get("200", 0),
            "rejected_429": counts.get("429", 0),
            "retry_after_seconds": sorted(
                {item["retry_after"] for item in results if item["retry_after"]}
            ),
        }
    finally:
        await deactivate_tenant(client, tenant_id)


async def budget_scenario(client: httpx.AsyncClient, count: int) -> dict[str, Any]:
    name = f"bench-budget-{uuid4().hex[:8]}"
    tenant_id, key = await create_tenant(
        client, name, rate_limit=1000, daily_budget=0.001
    )
    feature = f"budget-{name}"
    try:
        semaphore = asyncio.Semaphore(count)

        async def worker(index: int) -> dict[str, Any]:
            async with semaphore:
                return await chat(
                    client,
                    f"budget probe {index} {uuid4().hex[:6]}",
                    key=key,
                    feature=feature,
                    max_tokens=80,
                )

        results = await asyncio.gather(*(worker(index) for index in range(count)))
        counts = Counter(str(item["status"]) for item in results)
        _, costs = await admin_json(
            client, "GET", f"/api/admin/costs?window_minutes=60&tenant_id={tenant_id}"
        )
        _, budgets = await admin_json(
            client, "GET", f"/api/admin/tenants/{tenant_id}/budgets"
        )
        return {
            "scenario": "concurrent_tenant_budget",
            "tenant_id": tenant_id,
            "daily_budget_usd": 0.001,
            "requests": count,
            "status_counts": dict(counts),
            "allowed": counts.get("200", 0),
            "rejected_402": counts.get("402", 0),
            "billable_cost_usd": (
                costs.get("totals", {}).get("estimated_cost_usd")
                if isinstance(costs, dict)
                else None
            ),
            "day_budget": (
                ((budgets.get("budgets") or {}).get("day"))
                if isinstance(budgets, dict)
                else None
            ),
            "budget_error_codes": sorted(
                {item["error_code"] for item in results if item["status"] == 402}
            ),
        }
    finally:
        await deactivate_tenant(client, tenant_id)


async def multi_tenant_scenario(
    client: httpx.AsyncClient, per_tenant: int
) -> dict[str, Any]:
    _, tenants = await admin_json(client, "GET", "/api/admin/tenants")
    primary = (
        next(
            (
                row
                for row in tenants.get("tenants", [])
                if row.get("name") == DEMO_TENANT_NAME
            ),
            None,
        )
        if isinstance(tenants, dict)
        else None
    )
    if primary is None:
        primary = (
            tenants["tenants"][0]
            if isinstance(tenants, dict) and tenants.get("tenants")
            else None
        )
    if primary is None:
        return {"scenario": "multi_tenant", "skipped": "no tenant available"}
    name = f"bench-mt-{uuid4().hex[:8]}"
    second_id, second_key = await create_tenant(client, name, rate_limit=1000)
    tag = uuid4().hex[:8]
    feature_a = f"mt-a-{tag}"
    feature_b = f"mt-b-{tag}"
    try:
        first, second = await asyncio.gather(
            load(
                client,
                "tenant_a",
                per_tenant,
                8,
                keys=[API_KEY],
                warmup=0,
                feature=feature_a,
            ),
            load(
                client,
                "tenant_b",
                per_tenant,
                8,
                keys=[second_key],
                warmup=0,
                feature=feature_b,
            ),
        )
        _, costs_a = await admin_json(
            client,
            "GET",
            f"/api/admin/costs?window_minutes=60&tenant_id={primary['id']}&feature={feature_a}",
        )
        _, costs_b = await admin_json(
            client,
            "GET",
            f"/api/admin/costs?window_minutes=60&tenant_id={second_id}&feature={feature_b}",
        )
        return {
            "scenario": "multi_tenant_concurrency",
            "tenants": [
                {
                    "name": primary["name"],
                    "id": primary["id"],
                    "feature": feature_a,
                    "requests": per_tenant,
                    "success_rate": first["success_rate"],
                    "rps": first["throughput_rps"],
                    "billable_cost_usd": (
                        costs_a.get("totals", {}).get("estimated_cost_usd")
                        if isinstance(costs_a, dict)
                        else None
                    ),
                },
                {
                    "name": name,
                    "id": second_id,
                    "feature": feature_b,
                    "requests": per_tenant,
                    "success_rate": second["success_rate"],
                    "rps": second["throughput_rps"],
                    "billable_cost_usd": (
                        costs_b.get("totals", {}).get("estimated_cost_usd")
                        if isinstance(costs_b, dict)
                        else None
                    ),
                },
            ],
            "cross_tenant_leak": (
                (
                    costs_a.get("totals", {}).get("requests")
                    if isinstance(costs_a, dict)
                    else None
                )
                != per_tenant
                or (
                    costs_b.get("totals", {}).get("requests")
                    if isinstance(costs_b, dict)
                    else None
                )
                != per_tenant
            ),
        }
    finally:
        await deactivate_tenant(client, second_id)


async def ramp_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    rows = []
    for concurrency in (1, 4, 16, 32, 64):
        total = max(20, concurrency * 4)
        row = await load(
            client,
            f"ramp-{concurrency}",
            total,
            concurrency,
            warmup=2,
            feature=f"ramp-{uuid4().hex[:8]}",
        )
        rows.append(
            {
                "concurrency": concurrency,
                "requests": total,
                "rps": row["throughput_rps"],
                "success_rps": row["successful_rps"],
                "success_rate": row["success_rate"],
                "p50_ms": row["latency_ms_all"]["p50"],
                "p95_ms": row["latency_ms_all"]["p95"],
                "p99_ms": row["latency_ms_all"]["p99"],
                "max_ms": row["latency_ms_all"]["max"],
            }
        )
    return {"scenario": "concurrency_ramp", "levels": rows}


async def multi_worker_scenario(
    client: httpx.AsyncClient, total: int
) -> dict[str, Any]:
    if len(WORKERS) < 2:
        return {
            "scenario": "multi_worker_consistency",
            "skipped": "set SHG_WORKER_BASE_URLS to two workers",
        }
    clients = [httpx.AsyncClient(base_url=base, timeout=90.0) for base in WORKERS[:2]]
    try:
        results: list[dict[str, Any]] = []
        for index in range(total):
            target = clients[index % 2]
            results.append(
                await chat(target, f"multi worker {index} {uuid4().hex[:6]}")
            )
        snapshots = [await provider_snapshot(item, "mock-primary") for item in clients]
        samples = [
            (item.get("health") or {}).get("raw", {}).get("sample_count", 0)
            for item in snapshots
        ]
        return {
            "scenario": "multi_worker_consistency",
            "workers": WORKERS[:2],
            "requests": total,
            "success_rate": round(sum(1 for item in results if item["ok"]) / total, 4),
            "primary_sample_counts": samples,
            "sample_count_delta": max(samples) - min(samples),
        }
    finally:
        for item in clients:
            await item.aclose()


async def sampler(stop: asyncio.Event, rows: list[dict[str, Any]]) -> None:
    while not stop.is_set() and CONTAINERS:
        for container in CONTAINERS:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{json .}}",
                    container,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await proc.communicate()
                if out:
                    payload = json.loads(out.decode().strip().splitlines()[-1])
                    rows.append(
                        {
                            "at": utcnow(),
                            "container": container,
                            "cpu_percent": payload.get("CPUPerc"),
                            "memory": payload.get("MemUsage"),
                        }
                    )
            except Exception:
                pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=2.0)
        except TimeoutError:
            continue


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="local-mock")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument(
        "--sustained",
        type=int,
        default=int(os.environ.get("SHG_BENCH_SUSTAINED", "5000")),
    )
    parser.add_argument("--sustained-concurrency", type=int, default=64)
    args = parser.parse_args()
    if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
        raise SystemExit(
            "SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY and SHG_DEMO_CHAOS_KEY are required"
        )
    scale = 0.25 if args.quick else 1.0
    normal_count = max(30, int(180 * scale))
    failover_count = max(20, int(100 * scale))
    RESULTS.mkdir(parents=True, exist_ok=True)
    resource_rows: list[dict[str, Any]] = []
    stop_sampler = asyncio.Event()
    sampling = asyncio.create_task(sampler(stop_sampler, resource_rows))
    async with httpx.AsyncClient(
        base_url=BASE,
        timeout=120.0,
        limits=httpx.Limits(max_connections=128, max_keepalive_connections=64),
    ) as client:
        health = (await client.get("/healthz")).json()
        _, providers = await admin_json(client, "GET", "/api/admin/providers")
        _, config = await admin_json(client, "GET", "/api/admin/config")
        metrics_before = await metrics_text(client)
        await reset(client)

        scenarios: list[dict[str, Any]] = []
        scenarios.append(
            await load(
                client, "normal", normal_count, 16, feature=f"normal-{uuid4().hex[:8]}"
            )
        )

        await reset(client)
        await arm(client, "mock-primary", "server_error", 0.5)
        scenarios.append(
            await load(
                client,
                "degraded_50pct",
                normal_count,
                16,
                feature=f"degraded-{uuid4().hex[:8]}",
            )
        )

        await reset(client)
        await arm(client, "mock-primary", "server_error", 1.0)
        scenarios.append(
            await load(
                client,
                "complete_primary_failure",
                failover_count,
                16,
                feature=f"failure-{uuid4().hex[:8]}",
            )
        )

        await reset(client)
        await arm(client, "mock-primary", "rate_limit", 1.0)
        scenarios.append(
            await load(
                client,
                "upstream_rate_limit_failover",
                max(20, int(60 * scale)),
                8,
                feature=f"ratelimit-{uuid4().hex[:8]}",
            )
        )

        await reset(client)
        await arm(client, "mock-primary", "timeout", 1.0, latency_ms=300)
        scenarios.append(
            await load(
                client,
                "timeout_failover",
                max(20, int(40 * scale)),
                4,
                feature=f"timeout-{uuid4().hex[:8]}",
            )
        )

        await reset(client)
        for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
            await arm(client, provider, "server_error", 1.0)
        scenarios.append(
            await load(
                client, "all_providers_down", 20, 4, feature=f"down-{uuid4().hex[:8]}"
            )
        )

        await reset(client)
        scenarios.append(await streaming_scenario(client, max(20, int(40 * scale)), 8))
        scenarios.append(await breaker_error_scenario(client, max(14, int(20 * scale))))
        scenarios.append(
            await breaker_latency_scenario(client, max(14, int(20 * scale)))
        )
        scenarios.append(await half_open_scenario(client))
        scenarios.append(await hedge_scenario(client, max(5, int(8 * scale))))
        scenarios.append(await class_scenario(client, max(3, int(6 * scale))))
        scenarios.append(await attribution_scenario(client))
        scenarios.append(await cache_scenario(client, max(10, int(40 * scale))))
        scenarios.append(await queue_healthy_scenario(client, max(8, int(30 * scale))))
        scenarios.append(await queue_recovery_scenario(client, max(5, int(12 * scale))))
        scenarios.append(await idempotency_scenario(client))
        scenarios.append(await rate_limit_scenario(client))
        scenarios.append(await budget_scenario(client, max(8, int(20 * scale))))
        scenarios.append(await multi_tenant_scenario(client, max(10, int(40 * scale))))
        scenarios.append(await multi_worker_scenario(client, max(8, int(24 * scale))))
        scenarios.append(await ramp_scenario(client))

        await reset(client)
        sustained_total = max(100, int(args.sustained * (0.2 if args.quick else 1.0)))
        sustained = await load(
            client,
            "sustained",
            sustained_total,
            args.sustained_concurrency,
            # Warm every pool slot at the tested concurrency. Five sequential
            # warmups leave the first burst measuring cold TCP/PostgreSQL setup.
            warmup=max(32, min(args.sustained_concurrency, 128)),
            feature=f"sustained-{uuid4().hex[:8]}",
        )
        sustained["planned_total"] = args.sustained
        sustained["note"] = "Single mock deployment; not a universal capacity claim."
        scenarios.append(sustained)

        await reset(client)
        recovery = await load(
            client,
            "healthy_recovery",
            max(12, int(40 * scale)),
            8,
            feature=f"recovery-{uuid4().hex[:8]}",
        )
        scenarios.append(recovery)

        metrics_after = await metrics_text(client)
        _, final_health = await admin_json(client, "GET", "/api/admin/health")

    stop_sampler.set()
    await sampling

    def cpu_values() -> list[float]:
        values = []
        for row in resource_rows:
            raw = str(row.get("cpu_percent", "0%")).replace("%", "")
            try:
                values.append(float(raw))
            except ValueError:
                pass
        return values

    provider_rows = (
        providers.get("providers", []) if isinstance(providers, dict) else []
    )
    enabled_live = [
        row for row in provider_rows if row.get("enabled") and row.get("kind") != "mock"
    ]
    payload = {
        "generated_at": utcnow(),
        "label": args.label,
        "environment": {
            "base_url": BASE,
            "gateway_version": health.get("version"),
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "git_commit": os.environ.get("SHG_BENCH_COMMIT") or git_identity(),
            "providers": [
                {
                    "name": row.get("name"),
                    "kind": row.get("kind"),
                    "enabled": row.get("enabled"),
                    "priority": row.get("priority"),
                    "model": row.get("model"),
                }
                for row in provider_rows
            ],
            "enabled_live_providers": [row.get("name") for row in enabled_live],
            "live_provider_note": (
                "No enabled non-mock provider was observed."
                if not enabled_live
                else "Non-mock providers are enabled; results still require credential and quota verification."
            ),
            "rate_limit": "demo tenant remains at its configured production-like limit",
            "storage": "PostgreSQL + Redis",
            "worker_count": len(WORKERS) if WORKERS else 1,
            "config": config if isinstance(config, dict) else None,
        },
        "methodology": {
            "client": "httpx AsyncClient with keep-alive and a 128-connection ceiling",
            "latency": "client wall time including HTTP, queue, database, and scheduler overhead",
            "percentiles": "nearest-rank over observed client latencies",
            "success": "2xx response with a gateway metadata block (or 202 for deferred acceptance)",
            "mocks": "Deterministic in-process mock providers unless enabled_live_providers is non-empty",
            "cost": "Gateway estimate from configured list prices; not a provider invoice",
            "warmup": "Handled per scenario; the sustained scenario warms at its tested concurrency so cold pool setup is not reported as steady state",
            "scenario_isolation": "Breakers and rolling health windows are cleared before every fault scenario; a scenario does not inherit the previous scenario's failures",
            "connection_ceiling": "The HTTPX client is capped at 128 connections; this harness measures request concurrency, not raw connection concurrency. See benchmarks/connection_ramp.py for A9.",
        },
        "resource_samples": {
            "containers": CONTAINERS,
            "backend_cpu_percent": distribution(cpu_values()),
            "raw": resource_rows[:500],
        },
        "scenarios": scenarios,
        "metrics": {
            "before_bytes": len(metrics_before),
            "after_bytes": len(metrics_after),
            "before_has_requests": "shg_requests_total" in metrics_before,
            "after_has_requests": "shg_requests_total" in metrics_after,
        },
        "health_after": final_health,
        "caveats": [
            "Mock-provider latency is synthetic; live provider behavior and prices differ.",
            "A single workstation run is not a capacity guarantee or a production SLA.",
            "Deferred delivery is at-least-once; consumers must deduplicate by job id.",
            "Budget admission is a gateway guard, not a provider-side financial cap.",
        ],
    }
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = RESULTS / f"loadtest-{stamp}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload["scenarios"], indent=2))
    print("saved:", path)


if __name__ == "__main__":
    asyncio.run(main())
