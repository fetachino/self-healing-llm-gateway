"""True concurrent-connection ramp for the v1.5 A9 evidence run.

Each level opens N raw TCP sockets and keeps them open until the HTTP response
completes. This is deliberately different from benchmarks/loadtest.py: HTTPX
caps its pool at 128 connections, so that harness measures request concurrency,
not connection concurrency. The output records opened sockets, peak in-process
HTTP activity, first-byte latency, failures, and container resource samples so a
level is only marked "attained" when the connections actually reached the app.

Usage (PowerShell):

    $env:SHG_BASE_URL="http://127.0.0.1:8000"
    $env:SHG_DEMO_API_KEY="..."
    $env:SHG_METRICS_TOKEN="..."
    python benchmarks/connection_ramp.py --levels 64,128,256
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx

BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
METRICS_TOKEN = os.environ.get("SHG_METRICS_TOKEN", "")
DEMO_TENANT_NAME = os.environ.get("SHG_DEMO_TENANT_NAME", "Demo Workspace")
CONTAINERS = [
    item.strip()
    for item in os.environ.get("SHG_BENCH_CONTAINERS", "").split(",")
    if item.strip()
]
ACTIVE_RE = re.compile(r"^shg_http_requests_active\s+([0-9.]+)$", re.MULTILINE)
RESULTS = Path(__file__).resolve().parent.parent / "docs" / "evidence"


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return round(float(ordered[index]), 2)


def distribution(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 2),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 2),
    }


def docker_stats(container: str) -> dict[str, Any] | None:
    import subprocess

    try:
        completed = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}", container],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if completed.stdout.strip():
            row = json.loads(completed.stdout.strip().splitlines()[-1])
            return {
                "at": utcnow(),
                "container": container,
                "cpu_percent": row.get("CPUPerc"),
                "memory": row.get("MemUsage"),
                "pids": row.get("PIDs"),
            }
    except Exception:
        return None
    return None


async def sample_containers(stop: asyncio.Event, rows: list[dict[str, Any]]) -> None:
    while not stop.is_set():
        for container in CONTAINERS:
            row = await asyncio.to_thread(docker_stats, container)
            if row:
                rows.append(row)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            continue


async def metrics_text(client: httpx.AsyncClient) -> str:
    if not METRICS_TOKEN:
        return ""
    response = await client.get(
        "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
    )
    return response.text if response.status_code == 200 else ""


async def sample_metrics(stop: asyncio.Event, rows: list[dict[str, Any]]) -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=10.0) as client:
        while not stop.is_set():
            try:
                text = await metrics_text(client)
                match = ACTIVE_RE.search(text)
                if match:
                    rows.append({"at": utcnow(), "active": float(match.group(1))})
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.25)
            except TimeoutError:
                continue


def request_bytes(sequence: int) -> bytes:
    body = json.dumps(
        {
            "model": "smart-chat",
            "messages": [
                {"role": "user", "content": f"connection ramp {sequence} {uuid4().hex}"}
            ],
            "max_tokens": 8,
            "cache": False,
        }
    ).encode()
    host = urlparse(BASE).netloc
    head = (
        "POST /v1/chat/completions HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Authorization: Bearer {API_KEY}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode()
    return head + body


async def open_socket(
    host: str, port: int, timeout: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port), timeout=timeout
    )
    return reader, writer


def parse_server_timing(value: bytes) -> tuple[dict[str, float], dict[str, float]]:
    wall: dict[str, float] = {}
    cpu: dict[str, float] = {}
    for metric in value.decode("latin-1", "replace").split(","):
        fields = [field.strip() for field in metric.strip().split(";")]
        if not fields or "=" not in "".join(fields[1:]):
            continue
        name = fields[0]
        for field in fields[1:]:
            key, _, raw = field.partition("=")
            try:
                number = float(raw)
            except ValueError:
                continue
            if key == "dur":
                wall[name] = wall.get(name, 0.0) + number
            elif key == "cpu":
                cpu[name] = cpu.get(name, 0.0) + number
    return wall, cpu


async def exchange(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    payload: bytes,
    send_started: float,
    timeout: float,
) -> dict[str, Any]:
    error: str | None = None
    status = 0
    ttfb_ms = 0.0
    phase_wall: dict[str, float] = {}
    phase_cpu: dict[str, float] = {}
    try:
        writer.write(payload)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        ttfb_ms = (time.perf_counter() - send_started) * 1000
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = status_line.split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        headers = {}
        for line in head.split(b"\r\n")[1:]:
            if b":" in line:
                key, _, value = line.partition(b":")
                headers[key.strip().lower()] = value.strip()
        if b"content-length" in headers:
            body = await asyncio.wait_for(
                reader.readexactly(int(headers[b"content-length"])), timeout=timeout
            )
        elif headers.get(b"transfer-encoding", b"").lower() == b"chunked":
            chunks = []
            while True:
                size_line = await asyncio.wait_for(
                    reader.readuntil(b"\r\n"), timeout=timeout
                )
                size = int(size_line.split(b";", 1)[0], 16)
                if size == 0:
                    await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=timeout)
                    break
                chunks.append(
                    await asyncio.wait_for(reader.readexactly(size), timeout=timeout)
                )
                await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
            body = b"".join(chunks)
        else:
            body = b""
        if b"server-timing" in headers:
            phase_wall, phase_cpu = parse_server_timing(headers[b"server-timing"])
        if status != 200:
            error = status_line + " " + body[:200].decode("utf-8", "replace")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
    return {
        "status": status,
        "ttfb_ms": round(ttfb_ms, 2),
        "phase_wall": phase_wall,
        "phase_cpu": phase_cpu,
        "error": error,
    }


async def one_level(
    level: int, *, timeout: float, connect_timeout: float
) -> dict[str, Any]:
    parsed = urlparse(BASE)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    opened: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    open_errors: list[str] = []
    open_started = time.perf_counter()

    async def open_one() -> None:
        try:
            opened.append(await open_socket(host, port, connect_timeout))
        except Exception as exc:
            open_errors.append(f"{type(exc).__name__}: {exc}")

    await asyncio.gather(*(open_one() for _ in range(level)))
    connected_ms = (time.perf_counter() - open_started) * 1000

    stop = asyncio.Event()
    active_rows: list[dict[str, Any]] = []
    container_rows: list[dict[str, Any]] = []
    metrics_task = asyncio.create_task(sample_metrics(stop, active_rows))
    container_task = asyncio.create_task(sample_containers(stop, container_rows))
    await asyncio.sleep(0.5)
    send_started = time.perf_counter()
    results = await asyncio.gather(
        *(
            exchange(reader, writer, request_bytes(index), send_started, timeout)
            for index, (reader, writer) in enumerate(opened)
        ),
        return_exceptions=True,
    )
    wall_ms = (time.perf_counter() - send_started) * 1000
    stop.set()
    await asyncio.gather(metrics_task, container_task, return_exceptions=True)
    clean = [row for row in results if isinstance(row, dict)]
    for row in results:
        if isinstance(row, BaseException):
            clean.append(
                {"status": 0, "ttfb_ms": 0.0, "error": f"{type(row).__name__}: {row}"}
            )
    ok = [row for row in clean if row["status"] == 200 and not row["error"]]
    phase_wall: dict[str, list[float]] = {}
    phase_cpu: dict[str, list[float]] = {}
    for row in ok:
        for name, value in row.get("phase_wall", {}).items():
            phase_wall.setdefault(name, []).append(value)
        for name, value in row.get("phase_cpu", {}).items():
            phase_cpu.setdefault(name, []).append(value)
    failing = Counter(
        str(row.get("error") or row.get("status"))[:180]
        for row in clean
        if not (row["status"] == 200 and not row["error"])
    )
    active_values = [float(row["active"]) for row in active_rows]
    peak_active = max(active_values, default=0.0)
    attained = (
        len(opened) >= level
        and len(ok) >= int(level * 0.99)
        and peak_active >= level * 0.90
    )
    return {
        "target_connections": level,
        "opened_connections": len(opened),
        "open_failures": len(open_errors),
        "open_error_sample": open_errors[:5],
        "connect_wall_ms": round(connected_ms, 2),
        "requests": len(clean),
        "http_200": len(ok),
        "success_rate": round(len(ok) / level, 4) if level else 0.0,
        "peak_active_http_requests": peak_active,
        "active_samples": len(active_values),
        "attainment_ratio": round(peak_active / level, 3) if level else 0.0,
        "attained": attained,
        "send_to_eof_wall_ms": round(wall_ms, 2),
        "throughput_connections_per_s": round(len(ok) / (wall_ms / 1000), 2)
        if wall_ms
        else 0.0,
        "ttfb_ms": distribution([row["ttfb_ms"] for row in ok]),
        "server_timing_ms": {
            name: distribution(values) for name, values in sorted(phase_wall.items())
        },
        "server_timing_cpu_ms": {
            name: distribution(values) for name, values in sorted(phase_cpu.items())
        },
        "failure_sample": failing.most_common(5),
        "active_series": active_values,
        "container_samples": container_rows,
    }


async def create_ramp_tenant() -> dict[str, Any] | None:
    """Create a no-budget tenant so the ramp measures gateway capacity, not
    serialized budget admission. Budgeted behavior is measured separately."""
    if not ADMIN_KEY:
        return None
    name = f"bench-conn-{uuid4().hex[:8]}"
    async with httpx.AsyncClient(
        base_url=BASE, timeout=30.0, trust_env=False
    ) as client:
        response = await client.post(
            "/api/admin/tenants",
            headers={"X-Admin-Key": ADMIN_KEY},
            json={
                "name": name,
                "rate_limit_rpm": 100_000,
                "daily_budget_usd": None,
                "monthly_budget_usd": None,
                "cache_enabled": False,
            },
        )
        response.raise_for_status()
        tenant = response.json()
        key_response = await client.post(
            f"/api/admin/tenants/{tenant['id']}/keys",
            headers={"X-Admin-Key": ADMIN_KEY},
            json={"name": "connection-ramp"},
        )
        key_response.raise_for_status()
        return {
            "tenant_id": tenant["id"],
            "tenant_name": name,
            "api_key": key_response.json()["api_key"],
            "daily_budget_usd": None,
            "monthly_budget_usd": None,
            "source": "created_for_ramp",
        }


async def deactivate_tenant(tenant_id: str) -> None:
    if not ADMIN_KEY:
        return
    async with httpx.AsyncClient(
        base_url=BASE, timeout=30.0, trust_env=False
    ) as client:
        await client.patch(
            f"/api/admin/tenants/{tenant_id}",
            headers={"X-Admin-Key": ADMIN_KEY},
            json={"is_active": False},
        )


async def warmup(count: int = 32) -> None:
    """Warm the DB pool and prepared statements before a timed level.

    A cold level pays PostgreSQL SCRAM authentication for every pool
    connection, which is startup cost rather than steady-state gateway cost.
    The harness records that separately by warming at the pool's concurrency.
    """
    limits = httpx.Limits(max_connections=count, max_keepalive_connections=count)
    async with httpx.AsyncClient(base_url=BASE, timeout=60.0, limits=limits) as client:

        async def one(index: int) -> None:
            await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {API_KEY}"},
                json={
                    "model": "smart-chat",
                    "messages": [{"role": "user", "content": f"warmup {index}"}],
                    "max_tokens": 8,
                    "cache": False,
                },
            )

        await asyncio.gather(*(one(index) for index in range(count)))
    await asyncio.sleep(1.0)


async def health() -> dict[str, Any]:
    async with httpx.AsyncClient(
        base_url=BASE, timeout=10.0, trust_env=False
    ) as client:
        response = await client.get("/healthz")
        return response.json()


async def reset_provider_health() -> dict[str, Any]:
    """Clear rolling health windows so a prior failed drill cannot poison a ramp."""
    if not ADMIN_KEY:
        return {"requested": True, "performed": False, "reason": "no admin key"}
    async with httpx.AsyncClient(base_url=BASE, timeout=30.0) as client:
        response = await client.get(
            "/api/admin/breakers", headers={"X-Admin-Key": ADMIN_KEY}
        )
        response.raise_for_status()
        names = sorted(response.json().get("breakers", {}))
        for name in names:
            reset = await client.post(
                f"/api/admin/providers/{name}/health/reset",
                headers={"X-Admin-Key": ADMIN_KEY},
            )
            reset.raise_for_status()
    return {"requested": True, "performed": True, "providers": names}


async def run(
    levels: list[int],
    timeout: float,
    connect_timeout: float,
    output: Path,
    reset_health: bool,
) -> dict[str, Any]:
    global API_KEY
    tenant = await create_ramp_tenant()
    if tenant is not None:
        API_KEY = tenant["api_key"]
    if not API_KEY:
        raise SystemExit("SHG_DEMO_API_KEY or SHG_DEMO_ADMIN_KEY is required")
    started_at = utcnow()
    rows: list[dict[str, Any]] = []
    stopped_early: str | None = None
    try:
        await warmup(128)
        for level in levels:
            reset = (
                await reset_provider_health() if reset_health else {"requested": False}
            )
            print(
                f"level {level}: opening (health reset={reset.get('performed', False)})",
                flush=True,
            )
            row = await one_level(
                level, timeout=timeout, connect_timeout=connect_timeout
            )
            row["health_reset"] = reset
            rows.append(row)
            print(
                f"level {level}: opened={row['opened_connections']} ok={row['http_200']} "
                f"peak_active={row['peak_active_http_requests']} attained={row['attained']}",
                flush=True,
            )
            if not row["attained"]:
                stopped_early = (
                    f"level {level} did not attain {level} concurrent in-app requests"
                )
                break
            await asyncio.sleep(2.0)
        result = {
            "scenario": "concurrent_connection_ramp",
            "started_at": started_at,
            "finished_at": utcnow(),
            "base_url": BASE,
            "gateway": await health(),
            "platform": platform.platform(),
            "python": sys.version,
            "worker_count": os.environ.get("SHG_WEB_WORKERS"),
            "web_limit_concurrency": os.environ.get("SHG_WEB_LIMIT_CONCURRENCY"),
            "web_backlog": os.environ.get("SHG_WEB_BACKLOG"),
            "containers": CONTAINERS,
            "tenant": (
                {key: value for key, value in tenant.items() if key != "api_key"}
                if tenant is not None
                else {"source": "existing_key", "tenant_name": DEMO_TENANT_NAME}
            ),
            "method": {
                "connections": "N raw asyncio TCP sockets opened before any request is sent",
                "request": "one POST /v1/chat/completions per connection, Connection: close, cache=false",
                "inflight": "peak shg_http_requests_active scraped every 250 ms",
                "attained": "opened >= N, HTTP 200 >= 99%, peak active >= 90% of N",
            },
            "client_process_cpu_s": round(time.process_time(), 3),
            "levels": rows,
            "stopped_early": stopped_early,
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return result
    finally:
        if tenant is not None:
            await deactivate_tenant(tenant["tenant_id"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--levels", default="64,128,256,512,1024,2048,5000")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--connect-timeout", type=float, default=30.0)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--reset-health", action="store_true")
    args = parser.parse_args()
    levels = [int(item) for item in args.levels.split(",") if item.strip()]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = args.output or RESULTS / f"connection-ramp-{stamp}.json"
    result = asyncio.run(
        run(levels, args.timeout, args.connect_timeout, output, args.reset_health)
    )
    print(
        json.dumps(
            {
                "output": str(output),
                "levels": len(result["levels"]),
                "stopped_early": result["stopped_early"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
