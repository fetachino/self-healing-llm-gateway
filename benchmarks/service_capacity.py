"""Measure service-level request capacity with staged closed-loop concurrency.

The connection-ramp result answers a different question: how many sockets can the
gateway hold open? This harness answers whether requests actually complete, at
what latency and with which dependencies under load. It records client statuses,
transport failures, provider-degradation behaviour, PostgreSQL activity, Redis
stats, queue depth and container CPU/memory for each level.

It is deliberately separate from the historical 5,000-socket run and from the
single-request overhead probe. All traffic uses deterministic mock providers
unless the deployment is configured otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "evidence"
BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")
METRICS_TOKEN = os.environ.get("SHG_METRICS_TOKEN", "")
PROMETHEUS = os.environ.get("SHG_PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "gateway")
POSTGRES_DB = os.environ.get("POSTGRES_DB", "gateway")
BACKEND_CONTAINER = os.environ.get(
    "SHG_BACKEND_CONTAINER", "self-healing-llm-gateway-backend-1"
)
POSTGRES_CONTAINER = os.environ.get(
    "SHG_POSTGRES_CONTAINER", "self-healing-llm-gateway-postgres-1"
)
REDIS_CONTAINER = os.environ.get(
    "SHG_REDIS_CONTAINER", "self-healing-llm-gateway-redis-1"
)
LEVELS = [
    int(item)
    for item in os.environ.get("SHG_CAPACITY_LEVELS", "1,4,16,32,64").split(",")
    if item.strip()
]
DURATION = float(os.environ.get("SHG_CAPACITY_DURATION", "10"))
DEGRADED_CONCURRENCY = int(os.environ.get("SHG_CAPACITY_DEGRADED", "32"))
ADMIN = {"X-Admin-Key": ADMIN_KEY}
CHAOS = {"X-Chaos-Key": CHAOS_KEY}


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def git_identity() -> str:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{commit}-dirty" if dirty else commit


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return round(float(ordered[index]), 2)


def distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "count": 0,
            "min": None,
            "mean": None,
            "p50": None,
            "p95": None,
            "p99": None,
            "max": None,
        }
    return {
        "count": len(values),
        "min": round(min(values), 2),
        "mean": round(statistics.fmean(values), 2),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 2),
    }


async def _subprocess(command: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        return ""
    return out.decode("utf-8", "replace").strip()


async def _docker_stats(container: str) -> dict[str, Any] | None:
    raw = await _subprocess(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{json .}}",
            container,
        ]
    )
    if not raw:
        return None
    try:
        payload = json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return {
        "cpu_percent": payload.get("CPUPerc"),
        "memory": payload.get("MemUsage"),
        "memory_percent": payload.get("MemPerc"),
    }


def _parse_percent(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return float(str(raw).strip().rstrip("%"))
    except ValueError:
        return None


def _parse_mib(raw: str | None) -> float | None:
    if not raw:
        return None
    value = str(raw).split("/", 1)[0].strip()
    units = {"GiB": 1024, "MiB": 1, "KiB": 1 / 1024, "B": 1 / (1024 * 1024)}
    for suffix, factor in units.items():
        if value.endswith(suffix):
            try:
                return round(float(value[: -len(suffix)].strip()) * factor, 2)
            except ValueError:
                return None
    return None


async def _psql(sql: str) -> list[list[str]]:
    raw = await _subprocess(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            POSTGRES_USER,
            "-d",
            POSTGRES_DB,
            "-t",
            "-A",
            "-F",
            "\t",
            "-c",
            sql,
        ]
    )
    rows: list[list[str]] = []
    for line in raw.splitlines():
        if line.strip():
            rows.append(line.split("\t"))
    return rows


async def _db_snapshot() -> dict[str, Any]:
    rows = await _psql(
        "SELECT count(*) FILTER (WHERE state = 'active'), "
        "count(*) FILTER (WHERE wait_event_type IS NOT NULL AND state <> 'idle'), "
        "count(*) FILTER (WHERE wait_event_type = 'Lock'), "
        "count(*) FILTER (WHERE wait_event_type = 'ClientRead'), count(*) "
        "FROM pg_stat_activity WHERE datname = current_database();"
    )
    activity = [int(value) for value in rows[0]] if rows else [0, 0, 0, 0, 0]
    rows = await _psql(
        "SELECT xact_commit, xact_rollback, blk_read_time, blk_write_time, "
        "temp_bytes, deadlocks FROM pg_stat_database "
        "WHERE datname = current_database();"
    )
    database = rows[0] if rows else ["0"] * 6
    return {
        "active": activity[0],
        "nonidle_waiting": activity[1],
        "lock_waiting": activity[2],
        "client_read": activity[3],
        "connections": activity[4],
        "xact_commit": int(database[0] or 0),
        "xact_rollback": int(database[1] or 0),
        "blk_read_time_ms": round(float(database[2] or 0), 2),
        "blk_write_time_ms": round(float(database[3] or 0), 2),
        "temp_bytes": int(database[4] or 0),
        "deadlocks": int(database[5] or 0),
    }


async def _redis_snapshot() -> dict[str, Any]:
    raw = await _subprocess(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", "INFO"]
    )
    values: dict[str, str] = {}
    for line in raw.splitlines():
        if ":" in line and not line.startswith("#"):
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip()
    keys = (
        "instantaneous_ops_per_sec",
        "total_commands_processed",
        "keyspace_hits",
        "keyspace_misses",
        "rejected_connections",
        "used_memory_human",
        "connected_clients",
    )
    return {key: values.get(key) for key in keys}


async def _prom_query(expression: str) -> float | None:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{PROMETHEUS}/api/v1/query", params={"query": expression}
            )
            payload = response.json()
            result = payload.get("data", {}).get("result", [])
            if not result:
                return None
            return float(result[0]["value"][1])
    except (httpx.HTTPError, ValueError, TypeError):
        return None


async def _prom_series(expression: str) -> dict[str, float]:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{PROMETHEUS}/api/v1/query", params={"query": expression}
            )
            payload = response.json()
            result = payload.get("data", {}).get("result", [])
            series: dict[str, float] = {}
            for item in result:
                key = str(item.get("metric", {}).get("le", ""))
                series[key] = float(item["value"][1])
            return series
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return {}


def _histogram_quantile(buckets: dict[str, float], quantile: float) -> float | None:
    """Interpolate a Prometheus histogram quantile from cumulative buckets."""
    points = sorted(
        (float(key), value) for key, value in buckets.items() if value is not None
    )
    if not points:
        return None
    total = points[-1][1]
    if total <= 0:
        return None
    target = total * quantile
    previous_bound = 0.0
    previous_count = 0.0
    for bound, count in points:
        if count < target:
            previous_bound, previous_count = bound, count
            continue
        if bound == float("inf"):
            return None
        if count <= previous_count:
            return bound * 1000
        ratio = (target - previous_count) / (count - previous_count)
        return (previous_bound + (bound - previous_bound) * ratio) * 1000
    return None


def _pool_quantiles(
    snapshot: dict[str, Any], baseline: dict[str, Any]
) -> dict[str, float | None]:
    current = snapshot.get("buckets") or {}
    before = baseline.get("buckets") or {}
    keys = set(current) | set(before)
    delta = {
        key: max(0.0, float(current.get(key, 0.0)) - float(before.get(key, 0.0)))
        for key in keys
    }
    total = max(
        0.0,
        float(snapshot.get("checkouts_total") or 0.0)
        - float(baseline.get("checkouts_total") or 0.0),
    )
    wait_current = snapshot.get("wait_buckets") or {}
    wait_before = baseline.get("wait_buckets") or {}
    wait_delta = {
        key: max(
            0.0, float(wait_current.get(key, 0.0)) - float(wait_before.get(key, 0.0))
        )
        for key in set(wait_current) | set(wait_before)
    }
    create_current = snapshot.get("create_buckets") or {}
    create_before = baseline.get("create_buckets") or {}
    create_delta = {
        key: max(
            0.0,
            float(create_current.get(key, 0.0)) - float(create_before.get(key, 0.0)),
        )
        for key in set(create_current) | set(create_before)
    }
    return {
        "checkout_p50_ms": _histogram_quantile(delta, 0.50),
        "checkout_p95_ms": _histogram_quantile(delta, 0.95),
        "checkout_p99_ms": _histogram_quantile(delta, 0.99),
        "checkouts_level": total,
        "wait_p50_ms": _histogram_quantile(wait_delta, 0.50),
        "wait_p95_ms": _histogram_quantile(wait_delta, 0.95),
        "wait_p99_ms": _histogram_quantile(wait_delta, 0.99),
        "waits_level": max(
            0.0,
            float(snapshot.get("waits_total") or 0.0)
            - float(baseline.get("waits_total") or 0.0),
        ),
        "create_p50_ms": _histogram_quantile(create_delta, 0.50),
        "create_p95_ms": _histogram_quantile(create_delta, 0.95),
        "create_p99_ms": _histogram_quantile(create_delta, 0.99),
        "creations_level": max(
            0.0,
            float(snapshot.get("creations_total") or 0.0)
            - float(baseline.get("creations_total") or 0.0),
        ),
        "checkout_timeouts_level": max(
            0.0,
            float(snapshot.get("checkout_timeouts_total") or 0.0)
            - float(baseline.get("checkout_timeouts_total") or 0.0),
        ),
        "connections_created_level": max(
            0.0,
            float(snapshot.get("connections_created_total") or 0.0)
            - float(baseline.get("connections_created_total") or 0.0),
        ),
        "connections_invalidated_level": max(
            0.0,
            float(snapshot.get("connections_invalidated_total") or 0.0)
            - float(baseline.get("connections_invalidated_total") or 0.0),
        ),
    }


async def _provider_state(client: httpx.AsyncClient) -> dict[str, Any] | None:
    try:
        response = await client.get("/api/admin/providers", headers=ADMIN)
        if response.status_code != 200:
            return None
        rows = {}
        for row in response.json().get("providers", []):
            health = row.get("health") or {}
            breaker = row.get("breaker") or {}
            raw = health.get("raw") or {}
            rows[row["name"]] = {
                "health_status": health.get("status"),
                "sample_count": raw.get("sample_count"),
                "error_rate": raw.get("error_rate"),
                "p95_ms": raw.get("p95_ms"),
                "breaker_state": breaker.get("state"),
                "open_reason": breaker.get("open_reason"),
                "opened_p95_ms": breaker.get("opened_p95_ms"),
                "opened_samples": breaker.get("opened_samples"),
                "cooldown_ms": breaker.get("cooldown_ms"),
                "escalations": breaker.get("escalations"),
            }
        return rows
    except (httpx.HTTPError, ValueError, KeyError):
        return None


async def _provider_latency() -> dict[str, Any]:
    return {
        "phase_p50_ms": await _prom_query(
            'histogram_quantile(0.50, sum by (le) (rate(shg_gateway_phase_seconds_bucket{phase="provider"}[1m]))) * 1000'
        ),
        "phase_p95_ms": await _prom_query(
            'histogram_quantile(0.95, sum by (le) (rate(shg_gateway_phase_seconds_bucket{phase="provider"}[1m]))) * 1000'
        ),
        "attempt_p50_ms": await _prom_query(
            "histogram_quantile(0.50, sum by (le) (rate(shg_provider_latency_seconds_bucket[1m]))) * 1000"
        ),
        "attempt_p95_ms": await _prom_query(
            "histogram_quantile(0.95, sum by (le) (rate(shg_provider_latency_seconds_bucket[1m]))) * 1000"
        ),
        "breaker_states": {
            provider: await _prom_query(
                'shg_circuit_breaker_state{provider="' + provider + '"}'
            )
            for provider in ("mock-primary", "mock-secondary", "mock-tertiary")
        },
    }


async def _pool_snapshot() -> dict[str, Any]:
    return {
        "buckets": await _prom_series(
            "sum by (le) (shg_db_pool_checkout_seconds_bucket)"
        ),
        "checkouts_total": await _prom_query("sum(shg_db_pool_checkout_seconds_count)"),
        "wait_buckets": await _prom_series(
            "sum by (le) (shg_db_pool_wait_seconds_bucket)"
        ),
        "waits_total": await _prom_query("sum(shg_db_pool_wait_seconds_count)"),
        "create_buckets": await _prom_series(
            "sum by (le) (shg_db_pool_connection_create_seconds_bucket)"
        ),
        "creations_total": await _prom_query(
            "sum(shg_db_pool_connection_create_seconds_count)"
        ),
        "checkout_timeouts_total": await _prom_query(
            "sum(shg_db_pool_checkout_timeouts_total)"
        ),
        "checked_out": await _prom_query("sum(shg_db_pool_checked_out)"),
        "size": await _prom_query("sum(shg_db_pool_size)"),
        "overflow": await _prom_query("sum(shg_db_pool_overflow)"),
        "connections_created_total": await _prom_query(
            "sum(shg_db_pool_connections_created_total)"
        ),
        "connections_invalidated_total": await _prom_query(
            "sum(shg_db_pool_connections_invalidated_total)"
        ),
    }


async def _queue_depth(client: httpx.AsyncClient) -> dict[str, Any] | None:
    try:
        response = await client.get("/api/admin/queue?limit=1", headers=ADMIN)
        if response.status_code != 200:
            return None
        payload = response.json()
        return {
            "depth": payload.get("depth"),
            "worker_running": payload.get("worker_running"),
        }
    except (httpx.HTTPError, ValueError):
        return None


async def _reset(client: httpx.AsyncClient) -> None:
    response = await client.get("/internal/chaos", headers=CHAOS)
    active = response.json() if response.status_code == 200 else {}
    active_map = active.get("active", active) if isinstance(active, dict) else {}
    if isinstance(active_map, dict):
        for provider in active_map:
            await client.delete(f"/internal/chaos/{provider}", headers=CHAOS)
    providers = await client.get("/api/admin/providers", headers=ADMIN)
    if providers.status_code == 200:
        for row in providers.json().get("providers", []):
            await client.post(
                f"/api/admin/providers/{row['name']}/health/reset", headers=ADMIN
            )
            await client.post(f"/api/admin/breakers/{row['name']}/reset", headers=ADMIN)


async def _arm(
    client: httpx.AsyncClient,
    provider: str,
    mode: str,
    rate: float,
    duration: float,
    *,
    latency_ms: int = 0,
) -> None:
    response = await client.post(
        "/internal/chaos",
        headers=CHAOS,
        json={
            "provider": provider,
            "mode": mode,
            "rate": rate,
            "latency_ms": latency_ms,
            "duration_seconds": max(1, int(duration) + 60),
        },
    )
    if response.status_code not in (200, 201):
        raise RuntimeError(
            f"chaos arm failed: {response.status_code} {response.text[:300]}"
        )


async def _sample_db(stop: asyncio.Event, samples: dict[str, Any]) -> None:
    while not stop.is_set():
        samples["db"].append(await _db_snapshot())
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.25)
        except TimeoutError:
            continue


async def _sample_redis(stop: asyncio.Event, samples: dict[str, Any]) -> None:
    while not stop.is_set():
        samples["redis"].append(await _redis_snapshot())
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.5)
        except TimeoutError:
            continue


async def _sample_containers(stop: asyncio.Event, samples: dict[str, Any]) -> None:
    while not stop.is_set():
        for name, container in (
            ("backend", BACKEND_CONTAINER),
            ("postgres", POSTGRES_CONTAINER),
            ("redis", REDIS_CONTAINER),
        ):
            stats = await _docker_stats(container)
            if stats:
                samples["containers"].setdefault(name, []).append(stats)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            continue


async def _sample_pool(stop: asyncio.Event, samples: dict[str, Any]) -> None:
    while not stop.is_set():
        samples["pool"].append(await _pool_snapshot())
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.5)
        except TimeoutError:
            continue


async def _sample_queue(
    stop: asyncio.Event, samples: dict[str, Any], client: httpx.AsyncClient
) -> None:
    while not stop.is_set():
        depth = await _queue_depth(client)
        if depth:
            samples["queue"].append(depth)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            continue


def _aggregate(samples: dict[str, Any]) -> dict[str, Any]:
    resources: dict[str, Any] = {}
    for name, rows in samples["containers"].items():
        cpu = [
            value
            for row in rows
            if (value := _parse_percent(row.get("cpu_percent"))) is not None
        ]
        memory = [
            value
            for row in rows
            if (value := _parse_mib(row.get("memory"))) is not None
        ]
        resources[name] = {
            "samples": len(rows),
            "cpu_percent_mean": round(statistics.fmean(cpu), 2) if cpu else None,
            "cpu_percent_max": round(max(cpu), 2) if cpu else None,
            "memory_mib_mean": round(statistics.fmean(memory), 2) if memory else None,
            "memory_mib_max": round(max(memory), 2) if memory else None,
        }
    db_rows = samples["db"]
    redis_rows = samples["redis"]
    pool_rows = samples.get("pool", [])
    pool_baseline = samples.get("pool_baseline", {})
    for row in pool_rows:
        row.update(_pool_quantiles(row, pool_baseline))
    queue_rows = [
        row["depth"] for row in samples["queue"] if row.get("depth") is not None
    ]
    return {
        "resources": resources,
        "postgres": {
            "samples": len(db_rows),
            "max_active": max((row["active"] for row in db_rows), default=0),
            "max_nonidle_waiting": max(
                (row["nonidle_waiting"] for row in db_rows), default=0
            ),
            "max_lock_waiting": max(
                (row["lock_waiting"] for row in db_rows), default=0
            ),
            "max_client_read": max((row["client_read"] for row in db_rows), default=0),
            "max_connections": max((row["connections"] for row in db_rows), default=0),
            "xact_commit": db_rows[-1]["xact_commit"] if db_rows else None,
            "xact_rollback": db_rows[-1]["xact_rollback"] if db_rows else None,
            "blk_read_time_ms": db_rows[-1]["blk_read_time_ms"] if db_rows else None,
            "blk_write_time_ms": db_rows[-1]["blk_write_time_ms"] if db_rows else None,
            "temp_bytes": db_rows[-1]["temp_bytes"] if db_rows else None,
            "deadlocks": db_rows[-1]["deadlocks"] if db_rows else None,
        },
        "redis": redis_rows[-1] if redis_rows else None,
        "db_pool": {
            "samples": len(pool_rows),
            "max_checked_out": max(
                (row.get("checked_out") or 0 for row in pool_rows), default=0
            ),
            "max_overflow": max(
                (row.get("overflow") or 0 for row in pool_rows), default=0
            ),
            "max_checkout_p95_ms": max(
                (row.get("checkout_p95_ms") or 0 for row in pool_rows), default=0
            ),
            "max_wait_p95_ms": max(
                (row.get("wait_p95_ms") or 0 for row in pool_rows), default=0
            ),
            "max_create_p95_ms": max(
                (row.get("create_p95_ms") or 0 for row in pool_rows), default=0
            ),
            "checkouts_during_level": (
                pool_rows[-1].get("checkouts_level") if pool_rows else None
            ),
            "waits_during_level": (
                pool_rows[-1].get("waits_level") if pool_rows else None
            ),
            "creations_during_level": (
                pool_rows[-1].get("creations_level") if pool_rows else None
            ),
            "checkout_timeouts_during_level": (
                pool_rows[-1].get("checkout_timeouts_level") if pool_rows else None
            ),
            "checkout_timeouts_total": (
                pool_rows[-1].get("checkout_timeouts_total") if pool_rows else None
            ),
            "connections_created_total": (
                pool_rows[-1].get("connections_created_total") if pool_rows else None
            ),
            "connections_invalidated_total": (
                pool_rows[-1].get("connections_invalidated_total")
                if pool_rows
                else None
            ),
        },
        "queue_depth_samples": len(queue_rows),
        "queue_depth_max_pending": max(
            (
                int(row.get("pending", 0) or 0) + int(row.get("running", 0) or 0)
                for row in queue_rows
            ),
            default=0,
        ),
    }


async def _request(
    client: httpx.AsyncClient, index: int, feature: str, timeout: float
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {API_KEY}"},
            json={
                "model": "smart-chat",
                "messages": [
                    {
                        "role": "user",
                        "content": f"capacity {feature} request {index} {uuid4().hex[:8]}",
                    }
                ],
                "temperature": 0,
                "max_tokens": 32,
                "feature": feature,
                "request_class": "default",
                "cache": False,
            },
            timeout=timeout,
        )
        elapsed = (time.perf_counter() - started) * 1000
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        gateway = payload.get("gateway", {}) if isinstance(payload, dict) else {}
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        return {
            "ok": response.status_code == 200 and bool(gateway),
            "status": response.status_code,
            "ms": elapsed,
            "provider": gateway.get("provider"),
            "error_code": error.get("code") if isinstance(error, dict) else None,
            "error_class": error.get("class") if isinstance(error, dict) else None,
        }
    except httpx.TimeoutException as exc:
        return {
            "ok": False,
            "status": 0,
            "ms": (time.perf_counter() - started) * 1000,
            "provider": None,
            "error_code": "timeout",
            "error_class": type(exc).__name__,
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status": 0,
            "ms": (time.perf_counter() - started) * 1000,
            "provider": None,
            "error_code": "connection_error",
            "error_class": type(exc).__name__,
        }


async def _level(
    client: httpx.AsyncClient,
    concurrency: int,
    duration: float,
    feature: str,
    timeout: float,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    lock = asyncio.Lock()

    async def worker(worker_id: int) -> None:
        index = 0
        while time.monotonic() < stop_at:
            row = await _request(
                client, worker_id * 1_000_000 + index, feature, timeout
            )
            index += 1
            async with lock:
                results.append(row)

    pool_baseline = await _pool_snapshot()
    stop_at = time.monotonic() + duration
    stop_sampler = asyncio.Event()
    samples: dict[str, Any] = {
        "pool_baseline": pool_baseline,
        "containers": {},
        "db": [],
        "redis": [],
        "queue": [],
        "pool": [],
    }
    samplers = [
        asyncio.create_task(_sample_db(stop_sampler, samples)),
        asyncio.create_task(_sample_redis(stop_sampler, samples)),
        asyncio.create_task(_sample_containers(stop_sampler, samples)),
        asyncio.create_task(_sample_queue(stop_sampler, samples, client)),
        asyncio.create_task(_sample_pool(stop_sampler, samples)),
    ]
    started = time.perf_counter()
    await asyncio.gather(*(worker(index) for index in range(concurrency)))
    wall = time.perf_counter() - started
    stop_sampler.set()
    await asyncio.gather(*samplers)
    successes = [row for row in results if row["ok"]]
    latencies = [float(row["ms"]) for row in results]
    success_latencies = [float(row["ms"]) for row in successes]
    end_pool = await _pool_snapshot()
    end_pool.update(_pool_quantiles(end_pool, pool_baseline))
    end_pool.pop("buckets", None)
    end_pool.pop("wait_buckets", None)
    end_pool.pop("create_buckets", None)
    return {
        "concurrency": concurrency,
        "target_duration_seconds": duration,
        "wall_seconds": round(wall, 3),
        "requests": len(results),
        "successful_requests": len(successes),
        "failed_requests": len(results) - len(successes),
        "success_rate": round(len(successes) / len(results), 4) if results else 0.0,
        "throughput_rps": round(len(results) / wall, 2) if wall else 0.0,
        "successful_rps": round(len(successes) / wall, 2) if wall else 0.0,
        "status_counts": dict(
            sorted(Counter(str(row["status"]) for row in results).items())
        ),
        "error_classes": dict(
            sorted(
                Counter(
                    str(
                        row.get("error_code") or row.get("error_class") or row["status"]
                    )
                    for row in results
                    if not row["ok"]
                ).items()
            )
        ),
        "timeouts": sum(1 for row in results if row.get("error_code") == "timeout"),
        "connection_failures": sum(
            1 for row in results if row.get("error_code") == "connection_error"
        ),
        "providers": dict(
            Counter(str(row["provider"]) for row in successes if row.get("provider"))
        ),
        "latency_ms_all": distribution(latencies),
        "latency_ms_success": distribution(success_latencies),
        **_aggregate(samples),
        "provider_latency": await _provider_latency(),
        "provider_state": await _provider_state(client),
        "db_pool_end_of_level": end_pool,
        "queue_depth": await _queue_depth(client),
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=DURATION)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
        raise SystemExit(
            "SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY and SHG_DEMO_CHAOS_KEY are required"
        )
    output = args.output or OUT / (
        "service-capacity-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json"
    )
    async with httpx.AsyncClient(
        base_url=BASE,
        timeout=args.timeout,
        limits=httpx.Limits(max_connections=256, max_keepalive_connections=128),
    ) as client:
        health = await client.get("/healthz")
        if health.status_code != 200:
            raise RuntimeError(f"gateway health returned {health.status_code}")
        created = await client.post(
            "/api/admin/tenants",
            headers=ADMIN,
            json={
                "name": f"capacity-{uuid4().hex[:8]}",
                "rate_limit_rpm": 100_000,
                "daily_budget_usd": None,
                "monthly_budget_usd": None,
                "cache_enabled": False,
            },
        )
        created.raise_for_status()
        tenant = created.json()
        key_response = await client.post(
            f"/api/admin/tenants/{tenant['id']}/keys",
            headers=ADMIN,
            json={"name": "capacity"},
        )
        key_response.raise_for_status()
        globals()["API_KEY"] = key_response.json()["api_key"]
        feature_base = f"capacity-{uuid4().hex[:8]}"
        await _reset(client)
        for index in range(5):
            await _request(client, index, f"warmup-{feature_base}", args.timeout)
        report: dict[str, Any] = {
            "scenario": "service_level_staged_concurrency",
            "method": "closed-loop HTTP requests; success requires a completed gateway response, not just an open socket",
            "started_at": utcnow(),
            "git": git_identity(),
            "environment": {
                "base_url": BASE,
                "provider_family": "deterministic mock",
                "tenant": "unbudgeted temporary tenant",
                "cache": False,
                "request_class": "default",
                "client_timeout_seconds": args.timeout,
                "duration_seconds_per_level": args.duration,
                "admission_limit": os.environ.get("SHG_WEB_LIMIT_CONCURRENCY"),
                "backend_workers": os.environ.get("SHG_WEB_WORKERS"),
                "db_pool": {
                    "size": os.environ.get("SHG_DB_POOL_SIZE", "10"),
                    "max_overflow": os.environ.get("SHG_DB_MAX_OVERFLOW", "20"),
                    "timeout": os.environ.get("SHG_DB_POOL_TIMEOUT", "30"),
                },
            },
            "levels": [],
        }
        try:
            for concurrency in LEVELS:
                report["levels"].append(
                    await _level(
                        client,
                        concurrency,
                        args.duration,
                        f"{feature_base}-normal-{concurrency}",
                        args.timeout,
                    )
                )
                await _reset(client)
            await _arm(client, "mock-primary", "server_error", 0.5, args.duration)
            slow_secondary_ms = int(
                os.environ.get("SHG_CAPACITY_SLOW_SECONDARY_MS", "0")
            )
            if slow_secondary_ms > 0:
                await _arm(
                    client,
                    "mock-secondary",
                    "slow",
                    1.0,
                    args.duration,
                    latency_ms=slow_secondary_ms,
                )
            degraded = await _level(
                client,
                DEGRADED_CONCURRENCY,
                args.duration,
                f"{feature_base}-degraded-{DEGRADED_CONCURRENCY}",
                args.timeout,
            )
            degraded["scenario"] = (
                "provider_degradation_50pct_primary_plus_slow_secondary"
                if slow_secondary_ms > 0
                else "provider_degradation_50pct_primary"
            )
            degraded["chaos"] = {
                "primary": {"mode": "server_error", "rate": 0.5},
                "secondary": (
                    {"mode": "slow", "latency_ms": slow_secondary_ms}
                    if slow_secondary_ms > 0
                    else None
                ),
            }
            report["levels"].append(degraded)
            await _reset(client)
            report["passed"] = all(
                row["requests"] > 0 and row["success_rate"] >= 0.95
                for row in report["levels"]
            )
        finally:
            await _reset(client)
            await client.patch(
                f"/api/admin/tenants/{tenant['id']}",
                headers=ADMIN,
                json={"is_active": False},
            )
        report["finished_at"] = utcnow()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(
            json.dumps(
                {"output": str(output), "passed": report.get("passed")}, indent=2
            )
        )
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
