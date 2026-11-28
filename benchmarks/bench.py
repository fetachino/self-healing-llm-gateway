"""Measured load scenarios against a locally running gateway.

Run: python benchmarks/bench.py
Requires the gateway on http://127.0.0.1:8000 with the seeded mock fleet.
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")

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


async def reset(client: httpx.AsyncClient) -> None:
    providers = (await client.get("/api/admin/providers", headers=ADMIN)).json()["providers"]
    for provider in providers:
        await client.delete(f"/internal/chaos/{provider['name']}", headers=CHAOS)
        await client.post(f"/api/admin/breakers/{provider['name']}/reset", headers=ADMIN)


async def arm(client: httpx.AsyncClient, provider: str, mode: str, rate: float) -> None:
    response = await client.post(
        "/internal/chaos",
        json={"provider": provider, "mode": mode, "rate": rate, "duration_seconds": 120, "latency_ms": 700},
        headers=CHAOS,
    )
    response.raise_for_status()


async def one(client: httpx.AsyncClient, prompt: str, *, temperature: float) -> dict[str, object]:
    started = time.perf_counter()
    try:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "smart-chat",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "max_tokens": 80,
            },
            headers=AUTH,
        )
        elapsed = (time.perf_counter() - started) * 1000
        return {
            "ok": response.status_code == 200,
            "status": response.status_code,
            "ms": elapsed,
            "provider": response.headers.get("X-Gateway-Provider"),
            "failovers": int(response.headers.get("X-Gateway-Failovers", "0") or 0),
            "cache": response.headers.get("X-Gateway-Cache", "miss"),
            "error": None if response.status_code == 200 else response.text[:300],
        }
    except httpx.HTTPError as exc:
        return {"ok": False, "status": 0, "ms": (time.perf_counter() - started) * 1000, "provider": None, "failovers": 0, "cache": "miss", "error": str(exc)}


async def run_load(client: httpx.AsyncClient, name: str, total: int, concurrency: int, *, temperature: float = 0.7) -> dict[str, object]:
    for index in range(5):
        await one(client, f"warmup {name} {index}", temperature=temperature)
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(index: int) -> dict[str, object]:
        async with semaphore:
            return await one(client, f"Benchmark {name} request {index} {uuid4().hex[:8]}", temperature=temperature)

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
        "wall_seconds": round(wall, 2),
        "throughput_rps": round(total / wall, 2),
        "success_rate": round(sum(1 for result in results if result["ok"]) / total, 4),
        "status_counts": dict(sorted(statuses.items())),
        "latency_ms": {
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "p99": percentile(latencies, 0.99),
            "mean": round(statistics.fmean(latencies), 2),
            "max": round(max(latencies), 2),
        },
        "providers": dict(providers),
        "requests_with_failover": sum(1 for result in results if int(result["failovers"]) > 0),
        "cache_hits": sum(1 for result in results if result["cache"] == "hit"),
        "errors": [result["error"] for result in results if result["error"]][:3],
    }


async def main() -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(base_url=BASE, timeout=90.0, limits=httpx.Limits(max_connections=64)) as client:
        await reset(client)
        normal = await run_load(client, "normal", 120, 16)

        await reset(client)
        await arm(client, "mock-primary", "server_error", 0.5)
        degraded = await run_load(client, "degraded", 120, 16)

        await reset(client)
        await arm(client, "mock-primary", "server_error", 1.0)
        failover = await run_load(client, "failover", 80, 16)

        await reset(client)
        cache_prompt = "Return the single word READY for this benchmark cache probe."
        cache_started = time.perf_counter()
        cache_results = [await one(client, cache_prompt, temperature=0) for _ in range(40)]
        cache_wall = time.perf_counter() - cache_started
        cache = {
            "scenario": "cache",
            "requests": 40,
            "concurrency": 1,
            "wall_seconds": round(cache_wall, 2),
            "throughput_rps": round(40 / cache_wall, 2),
            "cache_hits": sum(1 for result in cache_results if result["cache"] == "hit"),
            "latency_ms": {
                "p50": percentile([float(result["ms"]) for result in cache_results], 0.50),
                "p95": percentile([float(result["ms"]) for result in cache_results], 0.95),
                "mean": round(statistics.fmean(float(result["ms"]) for result in cache_results), 2),
            },
        }

        await reset(client)
        for index in range(10):
            await one(client, f"post-benchmark recovery {index}", temperature=0.8)

        payload = {
            "generated_at": datetime.now(UTC).isoformat(),
            "environment": {
                "base_url": BASE,
                "providers": "mock-primary (priority 10, 90 ms), mock-secondary (20, 140 ms), mock-tertiary (30, 210 ms)",
                "storage": "PostgreSQL 16 + Redis 7 (local Docker)",
                "server": "Uvicorn, async SQLAlchemy, single process",
                "rate_limit": "raised to 100000 rpm for load generation",
                "python": "3.12.10",
            },
            "notes": "Client-side latency includes HTTP overhead. Mock providers emulate upstream latency deterministically.",
            "scenarios": [normal, degraded, failover, cache],
        }
        path = RESULTS / f"benchmark-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(json.dumps(payload, indent=2))
        print("saved:", path)


if __name__ == "__main__":
    asyncio.run(main())
