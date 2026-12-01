"""Probe the replicated HA reference stack during a controlled failure.

This is a single-host, multi-container simulation. It must not be presented as
evidence of production multi-host high availability.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "shg-ha-replicated"
NETWORK = f"{PROJECT}-net"
REDIS_CONTAINERS = {
    "10.250.250.10": "redis-master",
    "10.250.250.11": "redis-replica-1",
    "10.250.250.12": "redis-replica-2",
}


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if not env_file.exists():
        return values
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'").strip('"')
    return values


def run(args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def container(name: str) -> str:
    return f"{PROJECT}-{name}-1"


def docker(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return run(["docker", *args], timeout=timeout)


def pg_topology(peer: str = "patroni-b") -> dict[str, Any]:
    proc = docker(
        "exec",
        container(peer),
        "patronictl",
        "-c",
        "/tmp/patroni.yml",
        "list",
        "--format",
        "json",
    )
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            rows = json.loads(line)
        except json.JSONDecodeError:
            continue
    leader = next(
        (row.get("Member") for row in rows if row.get("Role") == "Leader"),
        None,
    )
    return {
        "rows": rows,
        "leader": leader,
        "output_tail": (proc.stderr or proc.stdout)[-500:],
    }


def redis_topology() -> dict[str, Any]:
    proc = docker(
        "exec",
        container("sentinel-1"),
        "redis-cli",
        "-p",
        "26379",
        "sentinel",
        "get-master-addr-by-name",
        "shg-master",
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return {
        "master_host": lines[0] if lines else None,
        "master_port": lines[1] if len(lines) > 1 else None,
        "raw": proc.stdout.strip(),
        "error": proc.stderr.strip()[-500:],
    }


def lb_backends() -> dict[str, str]:
    try:
        response = httpx.get(
            "http://127.0.0.1:9404/stats;csv",
            timeout=2.0,
            verify=False,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - diagnostic snapshot
        return {"error": str(exc)}
    rows = list(csv.DictReader(io.StringIO(response.text)))
    result: dict[str, str] = {}
    for row in rows:
        name = row.get("svname") or ""
        if name in {"patroni-a", "patroni-b", "gateway-a", "gateway-b"}:
            result[name] = row.get("status") or "unknown"
    return result


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--scenario",
        choices=["pg-primary", "redis-primary", "gateway-a", "pg-partition"],
        required=True,
    )
    parser.add_argument("--url", default="https://localhost:9443")
    parser.add_argument("--duration", type=float, default=80.0)
    parser.add_argument("--interval", type=float, default=0.1)
    parser.add_argument("--failure-at", type=float, default=15.0)
    parser.add_argument("--restart-after", type=float, default=20.0)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    env = load_env()
    api_key = os.environ.get("SHG_BOOTSTRAP_API_KEY") or env.get(
        "SHG_BOOTSTRAP_API_KEY",
        "",
    )
    if not api_key:
        raise SystemExit("SHG_BOOTSTRAP_API_KEY is required")

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    body = {
        "model": "fast-chat",
        "messages": [{"role": "user", "content": "ha failover probe"}],
        "max_tokens": 8,
    }
    samples: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    topology: list[dict[str, Any]] = []

    def event(name: str, **extra: Any) -> None:
        events.append(
            {
                "at": now(),
                "elapsed_s": round(time.monotonic() - start, 3),
                "event": name,
                **extra,
            }
        )

    def snapshot() -> dict[str, Any]:
        if args.scenario.startswith("pg"):
            return {"pg": pg_topology(pg_peer), "lb": lb_backends()}
        if args.scenario == "redis-primary":
            return {"redis": redis_topology(), "lb": lb_backends()}
        return {"lb": lb_backends()}

    start = time.monotonic()
    failure_at = args.failure_at
    restart_at = failure_at + args.restart_after
    killed = False
    restarted = False
    disconnected = False
    pg_peer = "patroni-b"
    pg_leader_before = None
    redis_master_before = None
    if args.scenario.startswith("pg"):
        topology_now = pg_topology(pg_peer)
        pg_leader_before = topology_now["leader"]
        if not pg_leader_before:
            raise SystemExit(f"could not determine Patroni leader: {topology_now}")
        pg_peer = "patroni-b" if pg_leader_before == "patroni-a" else "patroni-a"
        target = container(pg_leader_before)
    elif args.scenario == "redis-primary":
        redis_master_before = redis_topology()
        host = redis_master_before.get("master_host") or ""
        redis_container = REDIS_CONTAINERS.get(host)
        if not redis_container:
            raise SystemExit(
                f"could not map Redis Sentinel master {host!r} to a container"
            )
        target = container(redis_container)
    else:
        target = container("gateway-a")

    event(
        "probe_started",
        scenario=args.scenario,
        target=target,
        target_role=pg_leader_before or (redis_master_before or {}).get("master_host"),
        url=args.url,
    )
    topology.append({"at": now(), "elapsed_s": 0.0, **snapshot()})

    with httpx.Client(verify=False, timeout=10.0) as client:
        next_request = 0.0
        next_snapshot = 0.0
        while (elapsed := time.monotonic() - start) < args.duration:
            if elapsed >= failure_at and not killed:
                if args.scenario == "pg-partition":
                    proc = docker("network", "disconnect", NETWORK, target)
                    disconnected = True
                    killed = True
                    event(
                        "network_disconnected",
                        returncode=proc.returncode,
                        stderr=proc.stderr[-500:],
                    )
                else:
                    proc = docker("kill", target)
                    killed = True
                    event(
                        "container_killed",
                        returncode=proc.returncode,
                        stderr=proc.stderr[-500:],
                    )
                topology.append(
                    {"at": now(), "elapsed_s": round(elapsed, 3), **snapshot()}
                )

            if elapsed >= restart_at and not restarted:
                if args.scenario == "pg-partition" and disconnected:
                    proc = docker(
                        "network",
                        "connect",
                        "--alias",
                        pg_leader_before or "unknown",
                        "--alias",
                        target,
                        NETWORK,
                        target,
                    )
                    restarted = True
                    event(
                        "network_reconnected",
                        returncode=proc.returncode,
                        stderr=proc.stderr[-500:],
                    )
                else:
                    proc = docker("start", target)
                    restarted = True
                    event(
                        "container_started",
                        returncode=proc.returncode,
                        stderr=proc.stderr[-500:],
                    )
                topology.append(
                    {"at": now(), "elapsed_s": round(elapsed, 3), **snapshot()}
                )

            if elapsed >= next_snapshot:
                topology.append(
                    {"at": now(), "elapsed_s": round(elapsed, 3), **snapshot()}
                )
                next_snapshot += 5.0

            if elapsed >= next_request:
                sample: dict[str, Any] = {
                    "at": now(),
                    "elapsed_s": round(elapsed, 3),
                    "status": None,
                    "latency_ms": None,
                    "error": None,
                    "provider": None,
                    "request_id": None,
                }
                started = time.perf_counter()
                try:
                    response = client.post(
                        f"{args.url}/v1/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=body,
                    )
                    sample["latency_ms"] = round(
                        (time.perf_counter() - started) * 1000, 2
                    )
                    sample["status"] = response.status_code
                    payload = response.json()
                    if response.status_code == 200:
                        sample["provider"] = (payload.get("gateway") or {}).get(
                            "provider"
                        )
                        sample["request_id"] = (payload.get("gateway") or {}).get(
                            "request_id"
                        )
                    else:
                        sample["error"] = (payload.get("error") or {}).get("code")
                        sample["request_id"] = (payload.get("error") or {}).get(
                            "request_id"
                        )
                except Exception as exc:  # noqa: BLE001 - record transport failure
                    sample["latency_ms"] = round(
                        (time.perf_counter() - started) * 1000, 2
                    )
                    sample["error"] = type(exc).__name__
                samples.append(sample)
                next_request += args.interval
            time.sleep(0.01)

    event("probe_finished")
    topology.append(
        {"at": now(), "elapsed_s": round(time.monotonic() - start, 3), **snapshot()}
    )

    statuses = Counter(str(item["status"]) for item in samples)
    errors = Counter(str(item["error"]) for item in samples if item["error"])
    successful = [item for item in samples if item["status"] == 200]
    latencies = sorted(item["latency_ms"] for item in successful)

    def quantile(frac: float) -> float | None:
        if not latencies:
            return None
        index = min(len(latencies) - 1, max(0, int(round(frac * (len(latencies) - 1)))))
        return latencies[index]

    result = {
        "generated_at": now(),
        "scenario": args.scenario,
        "topology_scope": "single-host multi-container simulation; not production multi-host HA",
        "url": args.url,
        "duration_s": args.duration,
        "interval_s": args.interval,
        "failure_at_s": args.failure_at,
        "restart_at_s": restart_at,
        "target": target,
        "target_role": pg_leader_before,
        "request_count": len(samples),
        "success_count": len(successful),
        "failure_count": len(samples) - len(successful),
        "success_rate": round(len(successful) / max(1, len(samples)), 4),
        "status_counts": dict(statuses),
        "error_counts": dict(errors),
        "latency_ms": {
            "p50": quantile(0.50),
            "p95": quantile(0.95),
            "p99": quantile(0.99),
            "max": max(latencies) if latencies else None,
        },
        "events": events,
        "topology": topology,
        "samples": samples,
    }
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "scenario",
                    "request_count",
                    "success_count",
                    "failure_count",
                    "success_rate",
                    "status_counts",
                    "error_counts",
                    "latency_ms",
                )
            },
            indent=2,
        )
    )
    print(f"evidence: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
