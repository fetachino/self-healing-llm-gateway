"""Reproducible benchmark suite against a running gateway with the mock fleet.

Run: python benchmarks/bench.py

The harness only uses the deterministic mock providers. It never calls a paid
provider. Configure SHG_DEMO_* credentials and, for the optional two-worker
check, SHG_WORKER_BASE_URLS=http://127.0.0.1:8000,http://127.0.0.1:8001.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")
WORKERS = [item.strip() for item in os.environ.get("SHG_WORKER_BASE_URLS", "").split(",") if item.strip()]

if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
    raise SystemExit(
        "Set SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY, and SHG_DEMO_CHAOS_KEY; "
        "the benchmark does not ship credentials."
    )

AUTH = {"Authorization": f"Bearer {API_KEY}"}
ADMIN = {"X-Admin-Key": ADMIN_KEY}
CHAOS = {"X-Chaos-Key": CHAOS_KEY}
ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "benchmarks" / "results"


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 2)


def distribution(values: list[float]) -> dict[str, float]:
    return {
        "mean": round(statistics.fmean(values), 2) if values else 0.0,
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 2) if values else 0.0,
    }


async def reset(client: httpx.AsyncClient) -> None:
    providers = (await client.get("/api/admin/providers", headers=ADMIN)).json()["providers"]
    for provider in providers:
        await client.delete(f"/internal/chaos/{provider['name']}", headers=CHAOS)
        await client.post(f"/api/admin/breakers/{provider['name']}/reset", headers=ADMIN)


async def arm(
    client: httpx.AsyncClient, provider: str, mode: str, rate: float, *, latency_ms: int = 700
) -> None:
    response = await client.post(
        "/internal/chaos",
        json={
            "provider": provider,
            "mode": mode,
            "rate": rate,
            "duration_seconds": 180,
            "latency_ms": latency_ms,
        },
        headers=CHAOS,
    )
    response.raise_for_status()


async def provider_snapshot(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    providers = (await client.get("/api/admin/providers", headers=ADMIN)).json()["providers"]
    return next(provider for provider in providers if provider["name"] == name)


async def one(
    client: httpx.AsyncClient,
    prompt: str,
    *,
    temperature: float = 0.7,
    feature: str = "benchmark",
    request_class: str = "default",
    cache: bool | None = False,
    model: str = "smart-chat",
) -> dict[str, Any]:
    started = time.perf_counter()
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": 80,
        "feature": feature,
        "request_class": request_class,
    }
    if cache is not None:
        body["cache"] = cache
    try:
        response = await client.post("/v1/chat/completions", json=body, headers=AUTH)
        elapsed = (time.perf_counter() - started) * 1000
        payload = response.json()
        metadata = payload.get("gateway", {}) if isinstance(payload, dict) else {}
        return {
            "ok": response.status_code == 200,
            "status": response.status_code,
            "ms": elapsed,
            "provider": metadata.get("provider"),
            "feature": metadata.get("feature"),
            "request_class": metadata.get("request_class"),
            "routing_reason": metadata.get("routing_reason"),
            "served_model": metadata.get("served_model"),
            "failovers": int(metadata.get("failovers", 0) or 0),
            "attempts": int(metadata.get("attempts", 0) or 0),
            "cache": "hit" if metadata.get("cache_hit") else "miss",
            "error": None if response.status_code == 200 else response.text[:300],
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
            "failovers": 0,
            "attempts": 0,
            "cache": "miss",
            "error": str(exc),
        }


async def one_stream(
    client: httpx.AsyncClient,
    prompt: str,
    *,
    temperature: float = 0.7,
    feature: str = "benchmark-stream",
    request_class: str = "interactive",
) -> dict[str, Any]:
    started = time.perf_counter()
    first_ms: float | None = None
    status = 0
    content: list[str] = []
    usage: dict[str, Any] = {}
    gateway: dict[str, Any] = {}
    chunks = 0
    error: str | None = None
    try:
        body = {
            "model": "smart-chat",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": 80,
            "feature": feature,
            "request_class": request_class,
            "stream": True,
        }
        async with client.stream("POST", "/v1/chat/completions", json=body, headers=AUTH) as response:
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
                    chunks += 1
                    if first_ms is None and payload.get("choices"):
                        first_ms = (time.perf_counter() - started) * 1000
                    for choice in payload.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content")
                        if piece:
                            content.append(piece)
                    if payload.get("usage"):
                        usage = payload["usage"]
                    if payload.get("gateway"):
                        gateway = payload["gateway"]
    except (httpx.HTTPError, ValueError) as exc:
        error = str(exc)
    total_ms = (time.perf_counter() - started) * 1000
    return {
        "ok": status == 200 and bool("".join(content).strip()) and bool(gateway),
        "status": status,
        "first_ms": first_ms,
        "total_ms": total_ms,
        "chunks": chunks,
        "provider": gateway.get("provider"),
        "billable_tokens": int(gateway.get("billable_tokens") or 0),
        "error": error,
    }


async def run_stream_load(
    client: httpx.AsyncClient,
    name: str,
    total: int,
    concurrency: int,
) -> dict[str, Any]:
    for index in range(3):
        await one_stream(client, f"stream warmup {name} {index}")
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, Any]:
        async with semaphore:
            return await one_stream(
                client,
                f"Streaming {name} request {index} {uuid4().hex[:8]}",
                feature=f"stream-{name}",
            )

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(index) for index in range(total)))
    wall = time.perf_counter() - started
    ttft = [float(item["first_ms"]) for item in results if item["first_ms"] is not None]
    total_ms = [float(item["total_ms"]) for item in results]
    return {
        "scenario": name,
        "requests": total,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(total / wall, 2),
        "success_rate": round(sum(1 for item in results if item["ok"]) / total, 4),
        "chunks": sum(int(item["chunks"]) for item in results),
        "time_to_first_token_ms": distribution(ttft),
        "latency_ms": distribution(total_ms),
        "providers": dict(Counter(str(item["provider"]) for item in results if item["ok"])),
        "errors": [item["error"] for item in results if item["error"]][:3],
    }


async def run_load(
    client: httpx.AsyncClient,
    name: str,
    total: int,
    concurrency: int,
    *,
    temperature: float = 0.7,
    feature: str = "benchmark",
    request_class: str = "default",
    cache: bool | None = False,
    warmup: bool = True,
) -> dict[str, Any]:
    if warmup:
        for index in range(5):
            await one(
                client,
                f"warmup {name} {index}",
                temperature=temperature,
                feature=f"warmup-{name}",
                request_class="interactive",
            )
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, Any]:
        async with semaphore:
            return await one(
                client,
                f"Benchmark {name} request {index} {uuid4().hex[:8]}",
                temperature=temperature,
                feature=feature,
                request_class=request_class,
                cache=cache,
            )

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(index) for index in range(total)))
    wall = time.perf_counter() - started
    latencies = [float(result["ms"]) for result in results]
    statuses = Counter(int(result["status"]) for result in results)
    providers = Counter(str(result["provider"]) for result in results if result["ok"])
    return {
        "scenario": name,
        "requests": total,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(total / wall, 2),
        "success_rate": round(sum(1 for result in results if result["ok"]) / total, 4),
        "status_counts": dict(sorted(statuses.items())),
        "latency_ms": distribution(latencies),
        "providers": dict(providers),
        "requests_with_failover": sum(1 for result in results if int(result["failovers"]) > 0),
        "failover_rate": round(
            sum(1 for result in results if int(result["failovers"]) > 0) / total, 4
        ),
        "cache_hits": sum(1 for result in results if result["cache"] == "hit"),
        "errors": [result["error"] for result in results if result["error"]][:3],
    }


async def wait_for_state(
    client: httpx.AsyncClient, name: str, state: str, timeout: float = 20.0
) -> dict[str, Any] | None:
    deadline = time.perf_counter() + timeout
    latest: dict[str, Any] | None = None
    while time.perf_counter() < deadline:
        latest = await provider_snapshot(client, name)
        if latest["breaker"]["state"] == state:
            return latest
        await asyncio.sleep(0.1)
    return latest


async def breaker_error_rate_scenario(client: httpx.AsyncClient, total: int) -> dict[str, Any]:
    await reset(client)
    await arm(client, "mock-primary", "server_error", 1.0)
    started = time.perf_counter()
    opened_at_request: int | None = None
    opened: dict[str, Any] | None = None
    results: list[dict[str, Any]] = []
    for index in range(total):
        results.append(
            await one(client, f"error-rate breaker {index} {uuid4().hex[:6]}", request_class="interactive")
        )
        snapshot = await provider_snapshot(client, "mock-primary")
        if snapshot["breaker"]["state"] == "open" and opened_at_request is None:
            opened_at_request = index + 1
            opened = snapshot
            break
    elapsed = time.perf_counter() - started
    await client.delete("/internal/chaos/mock-primary", headers=CHAOS)
    return {
        "scenario": "breaker_error_rate",
        "requests_until_open": opened_at_request,
        "duration_seconds": round(elapsed, 3),
        "threshold": opened["breaker"]["error_rate_threshold"] if opened else None,
        "open_reason": opened["breaker"]["open_reason"] if opened else None,
        "opened_error_rate": opened["breaker"]["opened_error_rate"] if opened else None,
        "sample_count": opened["breaker"]["opened_samples"] if opened else None,
        "request_success_rate": round(sum(1 for item in results if item["ok"]) / len(results), 4),
        "failover_rate": round(sum(1 for item in results if item["failovers"] > 0) / len(results), 4),
    }


async def breaker_latency_scenario(client: httpx.AsyncClient, total: int) -> dict[str, Any]:
    await reset(client)
    before = await provider_snapshot(client, "mock-primary")
    threshold = float(before["breaker"]["latency_p95_threshold_ms"])
    if threshold <= 0:
        return {
            "scenario": "breaker_latency_p95",
            "skipped": "SHG_BREAKER_P95_LATENCY_MS is 0; latency breaker is disabled",
        }
    await arm(client, "mock-primary", "slow", 1.0, latency_ms=max(700, int(threshold * 2)))
    opened: dict[str, Any] | None = None
    for index in range(total):
        await one(client, f"latency breaker {index} {uuid4().hex[:6]}", request_class="interactive")
        snapshot = await provider_snapshot(client, "mock-primary")
        if snapshot["breaker"]["state"] == "open":
            opened = snapshot
            break
    await client.delete("/internal/chaos/mock-primary", headers=CHAOS)
    return {
        "scenario": "breaker_latency_p95",
        "threshold_ms": threshold,
        "open_reason": opened["breaker"]["open_reason"] if opened else None,
        "opened_p95_ms": opened["breaker"]["opened_p95_ms"] if opened else None,
        "opened_samples": opened["breaker"]["opened_samples"] if opened else None,
        "opened": opened is not None,
    }


async def half_open_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    await arm(client, "mock-primary", "server_error", 1.0)
    for index in range(14):
        await one(client, f"open before probe {index} {uuid4().hex[:6]}", request_class="interactive")
    opened = await wait_for_state(client, "mock-primary", "open", timeout=5)
    if opened is None or opened["breaker"]["state"] != "open":
        return {"scenario": "half_open_recovery", "opened": False}
    await client.delete("/internal/chaos/mock-primary", headers=CHAOS)
    cooldown = float(opened["breaker"]["cooldown_remaining_ms"]) / 1000
    await asyncio.sleep(max(0.0, cooldown) + 0.3)
    first = await one(client, f"probe one {uuid4().hex[:6]}", request_class="interactive")
    after_first = await provider_snapshot(client, "mock-primary")
    second = await one(client, f"probe two {uuid4().hex[:6]}", request_class="interactive")
    after_second = await provider_snapshot(client, "mock-primary")
    return {
        "scenario": "half_open_recovery",
        "opened": True,
        "cooldown_seconds": cooldown,
        "probe_one_ok": first["ok"],
        "state_after_probe_one": after_first["breaker"]["state"],
        "probe_successes_after_one": after_first["breaker"]["probe_successes"],
        "required_probes": after_first["breaker"]["required_probes"],
        "probe_two_ok": second["ok"],
        "state_after_probe_two": after_second["breaker"]["state"],
        "probe_successes_after_two": after_second["breaker"]["probe_successes"],
    }


async def class_routing_scenario(client: httpx.AsyncClient, per_class: int) -> dict[str, Any]:
    await reset(client)
    classes = ("interactive", "high_reliability", "batch", "cost_sensitive", "standard")
    rows: dict[str, dict[str, Any]] = {}
    for request_class in classes:
        results = []
        for index in range(per_class):
            results.append(
                await one(
                    client,
                    f"class {request_class} {index} {uuid4().hex[:6]}",
                    request_class=request_class,
                )
            )
        provider_counts = Counter(str(item["provider"]) for item in results if item["ok"])
        rows[request_class] = {
            "success_rate": round(sum(1 for item in results if item["ok"]) / len(results), 4),
            "providers": dict(provider_counts),
            "sample_reason": next(
                (item["routing_reason"] for item in results if item["routing_reason"]), None
            ),
        }
    return {"scenario": "class_routing", "classes": rows}


async def attribution_scenario(client: httpx.AsyncClient) -> dict[str, Any]:
    await reset(client)
    # A run-local suffix makes the filtered queries exact even when a previous
    # benchmark left rows inside the same 60-minute usage window.
    tag = uuid4().hex[:8]
    logical = [
        ("checkout", "interactive"),
        ("checkout", "batch"),
        ("search", "cost_sensitive"),
        ("search", "high_reliability"),
        ("support", "standard"),
    ]
    planned = [(f"{name}-{tag}", request_class, name) for name, request_class in logical]
    responses = []
    for feature, request_class, _ in planned:
        responses.append(
            await one(
                client,
                f"attribution {feature} {request_class} {uuid4().hex[:6]}",
                feature=feature,
                request_class=request_class,
            )
        )
    correct = sum(
        1
        for (feature, request_class, _), response in zip(planned, responses, strict=True)
        if response["feature"] == feature and response["request_class"] == request_class
    )
    usage = (await client.get("/v1/usage?window_minutes=60", headers=AUTH)).json()
    costs = (await client.get("/api/admin/costs?window_minutes=60", headers=ADMIN)).json()
    usage_features = {row["feature"]: row["requests"] for row in usage["by_feature"]}
    usage_classes = {row["request_class"]: row["requests"] for row in usage["by_request_class"]}
    cost_features = {row["feature"]: row["requests"] for row in costs["by_feature"]}
    expected_features = Counter(name for name, _ in logical)
    filtered: dict[str, dict[str, Any]] = {}
    exact = 0
    for name, expected in expected_features.items():
        feature = f"{name}-{tag}"
        classes = [request_class for _, request_class, planned_name in planned if planned_name == name]
        filtered_usage = (
            await client.get(f"/v1/usage?window_minutes=60&feature={feature}", headers=AUTH)
        ).json()
        filtered_cost = (
            await client.get(f"/api/admin/costs?window_minutes=60&feature={feature}", headers=ADMIN)
        ).json()
        rows = filtered_usage["recent"]
        matched = (
            filtered_usage["totals"]["requests"] == expected
            and filtered_cost["totals"]["requests"] == expected
            and len(rows) == expected
            and all(row["feature"] == feature for row in rows)
            and all(row["provider"] and row["model"] for row in rows)
            and all(row["routing_reason"] for row in rows)
            and {row["request_class"] for row in rows} == set(classes)
        )
        exact += 1 if matched else 0
        filtered[name] = {
            "feature": feature,
            "request_classes": classes,
            "expected": expected,
            "usage_requests": filtered_usage["totals"]["requests"],
            "cost_requests": filtered_cost["totals"]["requests"],
            "providers": [row["provider"] for row in rows],
            "models": [row["model"] for row in rows],
            "exact": matched,
        }
    return {
        "scenario": "attribution",
        "requests": len(planned),
        "response_attribution_accuracy": round(correct / len(planned), 4),
        "filtered_attribution_accuracy": round(exact / len(expected_features), 4),
        "expected_features": dict(expected_features),
        "filtered_features": filtered,
        "usage_features": usage_features,
        "usage_classes": usage_classes,
        "admin_cost_features": cost_features,
        "usage_totals": usage["totals"],
        "cost_totals": costs["totals"],
    }


async def multi_worker_scenario(client: httpx.AsyncClient, total: int) -> dict[str, Any]:
    if len(WORKERS) < 2:
        return {
            "scenario": "multi_worker_consistency",
            "skipped": "set SHG_WORKER_BASE_URLS to two independently running gateway workers",
        }
    clients = [
        httpx.AsyncClient(base_url=base, timeout=60.0, headers=AUTH) for base in WORKERS[:2]
    ]
    try:
        results = [
            await one(clients[index % 2], f"multi worker {index} {uuid4().hex[:6]}")
            for index in range(total)
        ]
        snapshots = [
            await provider_snapshot(item, "mock-primary") for item in clients
        ]
        usage = [
            (await item.get("/v1/usage?window_minutes=60")).json() for item in clients
        ]
        samples = [item["health"]["raw"]["sample_count"] for item in snapshots]
        return {
            "scenario": "multi_worker_consistency",
            "workers": WORKERS[:2],
            "requests": total,
            "success_rate": round(sum(1 for item in results if item["ok"]) / total, 4),
            "primary_sample_counts": samples,
            "sample_count_delta": max(samples) - min(samples),
            "usage_totals": [item["totals"]["requests"] for item in usage],
        }
    finally:
        for item in clients:
            await item.aclose()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="smaller request counts")
    args = parser.parse_args()
    scale = 0.5 if args.quick else 1.0
    normal_count = max(20, int(120 * scale))
    degraded_count = max(20, int(120 * scale))
    failover_count = max(20, int(80 * scale))
    RESULTS.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(
        base_url=BASE, timeout=90.0, limits=httpx.Limits(max_connections=64)
    ) as client:
        version = (await client.get("/healthz")).json().get("version")
        await reset(client)
        normal = await run_load(client, "normal", normal_count, 16, feature="normal")

        await reset(client)
        await arm(client, "mock-primary", "server_error", 0.5)
        degraded = await run_load(client, "degraded_50pct", degraded_count, 16, feature="degraded")

        await reset(client)
        await arm(client, "mock-primary", "server_error", 1.0)
        failover = await run_load(
            client, "complete_primary_failure", failover_count, 16, feature="failure"
        )

        streaming = await run_stream_load(client, "streaming_sse", max(20, int(40 * scale)), 8)

        error_rate = await breaker_error_rate_scenario(client, 24)
        latency = await breaker_latency_scenario(client, 24)
        recovery = await half_open_scenario(client)
        classes = await class_routing_scenario(client, max(4, int(8 * scale)))
        attribution = await attribution_scenario(client)

        await reset(client)
        cache_feature = f"cache-{uuid4().hex[:8]}"
        cache_prompt = (
            "Return the single word READY for this benchmark cache probe "
            f"{cache_feature}."
        )
        started = time.perf_counter()
        cache_results = [
            await one(client, cache_prompt, temperature=0, feature=cache_feature, cache=True)
            for _ in range(40)
        ]
        cache_wall = time.perf_counter() - started
        cache_usage = (
            await client.get(f"/v1/usage?window_minutes=60&feature={cache_feature}", headers=AUTH)
        ).json()
        cache_costs = (
            await client.get(
                f"/api/admin/costs?window_minutes=60&feature={cache_feature}", headers=ADMIN
            )
        ).json()
        cache = {
            "feature": cache_feature,
            "scenario": "cache",
            "requests": 40,
            "concurrency": 1,
            "wall_seconds": round(cache_wall, 3),
            "throughput_rps": round(40 / cache_wall, 2),
            "cache_hits": sum(1 for item in cache_results if item["cache"] == "hit"),
            "cache_hit_rate": round(
                sum(1 for item in cache_results if item["cache"] == "hit") / len(cache_results), 4
            ),
            "cache_savings_usd": cache_usage["totals"]["cache_savings_usd"],
            "billable_cost_usd": cache_costs["totals"]["estimated_cost_usd"],
            "latency_ms": distribution([float(item["ms"]) for item in cache_results]),
        }

        multi_worker = await multi_worker_scenario(client, max(12, int(24 * scale)))
        await reset(client)
        healthy = await run_load(
            client, "healthy_recovery", 12, 4, feature="recovery", request_class="interactive"
        )
        final_provider = await provider_snapshot(client, "mock-primary")

        payload = {
            "generated_at": datetime.now(UTC).isoformat(),
            "environment": {
                "base_url": BASE,
                "gateway_version": version,
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "git_commit": os.environ.get("SHG_BENCH_COMMIT") or "unknown",
                "providers": (
                    "mock-primary (priority 10, 90 ms), mock-secondary (20, 140 ms), "
                    "mock-tertiary (30, 210 ms)"
                ),
                "storage": "PostgreSQL 16 + Redis 7 (local Docker)",
                "worker_count": len(WORKERS) if WORKERS else 1,
                "rate_limit": "raised for load generation",
                "breaker_policy": {
                    "error_rate": final_provider["breaker"]["error_rate_threshold"],
                    "p95_ms": final_provider["breaker"]["latency_p95_threshold_ms"],
                    "min_observations": final_provider["breaker"]["min_observations"],
                    "required_probes": final_provider["breaker"]["required_probes"],
                },
            },
            "methodology": {
                "client": "httpx AsyncClient, keep-alive, 64 connection ceiling",
                "latency": "client wall time including HTTP overhead",
                "percentiles": "nearest-rank over observed client latencies",
                "mocks": "Deterministic in-process mock providers; no paid API calls or traffic.",
                "cache": "Same deterministic prompt and temperature 0 for all cache requests.",
            },
            "scenarios": [
                normal,
                degraded,
                failover,
                streaming,
                error_rate,
                latency,
                recovery,
                classes,
                attribution,
                cache,
                multi_worker,
                healthy,
            ],
        }
        path = RESULTS / f"benchmark-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(json.dumps(payload, indent=2))
        print("saved:", path)


if __name__ == "__main__":
    asyncio.run(main())
