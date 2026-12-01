"""Check idempotency and ledger consistency across a Redis Sentinel failover.

Single-host simulation only. The probe writes raw evidence; it never prints
credentials.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "shg-ha-replicated"


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'").strip('"')
    return values


def docker(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def container(name: str) -> str:
    return f"{PROJECT}-{name}-1"


def sentinel_master() -> str | None:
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
    return f"{lines[0]}:{lines[1]}" if len(lines) > 1 else None


def pg_leader() -> str | None:
    proc = docker(
        "exec",
        container("patroni-b"),
        "patronictl",
        "-c",
        "/tmp/patroni.yml",
        "list",
        "--format",
        "json",
    )
    for line in proc.stdout.splitlines():
        if not line.startswith("["):
            continue
        try:
            rows = json.loads(line)
        except json.JSONDecodeError:
            continue
        return next(
            (row.get("Member") for row in rows if row.get("Role") == "Leader"), None
        )
    return None


def ledger_rows(key: str, password: str) -> dict[str, Any]:
    leader = pg_leader()
    if not leader:
        return {"error": "no Patroni leader"}
    sql = f"SELECT count(*), coalesce(string_agg(id, ','), '') FROM requests WHERE idempotency_key = '{key}'"
    proc = docker(
        "exec",
        "-e",
        f"PGPASSWORD={password}",
        container(leader),
        "psql",
        "-U",
        "postgres",
        "-d",
        "gateway",
        "-Atc",
        sql,
    )
    text = proc.stdout.strip()
    parts = text.split("|", 1) if text else []
    return {
        "leader": leader,
        "count": int(parts[0]) if parts and parts[0].isdigit() else None,
        "ids": parts[1].split(",") if len(parts) > 1 and parts[1] else [],
        "stderr": proc.stderr.strip()[-400:],
    }


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://localhost:9443")
    parser.add_argument("--output", required=True)
    parser.add_argument("--promotion-timeout", type=float, default=45.0)
    args = parser.parse_args()

    env = load_env()
    api_key = os.environ.get("SHG_BOOTSTRAP_API_KEY") or env.get(
        "SHG_BOOTSTRAP_API_KEY", ""
    )
    password = os.environ.get("POSTGRES_PASSWORD") or env.get("POSTGRES_PASSWORD", "")
    if not api_key or not password:
        raise SystemExit("bootstrap API key and POSTGRES_PASSWORD are required")

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    key = f"ha-idem-{int(time.time() * 1000)}"
    body = {
        "model": "fast-chat",
        "messages": [{"role": "user", "content": f"consistency {key}"}],
        "max_tokens": 8,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Idempotency-Key": key}
    events: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []

    def call(label: str) -> dict[str, Any]:
        record: dict[str, Any] = {
            "label": label,
            "at": now(),
            "status": None,
            "error": None,
        }
        started = time.perf_counter()
        try:
            with httpx.Client(verify=False, timeout=15.0) as client:
                response = client.post(
                    f"{args.url}/v1/chat/completions", headers=headers, json=body
                )
            record["status"] = response.status_code
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
            record["replayed"] = response.headers.get("Idempotency-Replayed")
            payload = response.json()
            gateway = payload.get("gateway") or {}
            record["request_id"] = gateway.get("request_id") or (
                payload.get("error") or {}
            ).get("request_id")
            record["provider"] = gateway.get("provider")
            record["content"] = (
                (payload.get("choices") or [{}])[0].get("message") or {}
            ).get("content")
            record["error_code"] = (payload.get("error") or {}).get("code")
        except Exception as exc:  # noqa: BLE001 - record transport failure
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
            record["error"] = type(exc).__name__
        requests.append(record)
        return record

    first = call("first")
    replay = call("immediate_replay")
    before_ledger = ledger_rows(key, password)
    master_before = sentinel_master()
    events.append(
        {"at": now(), "event": "killing_redis_master", "master": master_before}
    )
    kill = docker("kill", container("redis-master"))
    events.append({"at": now(), "event": "redis_killed", "returncode": kill.returncode})

    promoted = None
    deadline = time.monotonic() + args.promotion_timeout
    while time.monotonic() < deadline:
        current = sentinel_master()
        if current and master_before and current != master_before:
            promoted = current
            break
        time.sleep(1.0)
    events.append({"at": now(), "event": "promotion_observed", "master": promoted})

    after = call("after_promotion")
    after_ledger = ledger_rows(key, password)
    docker("start", container("redis-master"))
    events.append(
        {"at": now(), "event": "redis_restarted", "master": sentinel_master()}
    )

    result = {
        "generated_at": now(),
        "topology_scope": "single-host multi-container simulation; not production multi-host HA",
        "idempotency_key": key,
        "url": args.url,
        "redis_master_before": master_before,
        "redis_master_after": promoted,
        "requests": requests,
        "ledger_before": before_ledger,
        "ledger_after": after_ledger,
        "events": events,
        "checks": {
            "first_succeeded": first.get("status") == 200,
            "immediate_replay_header": replay.get("replayed") == "true",
            "promotion_observed": promoted is not None,
            "post_failover_replay_header": after.get("replayed") == "true",
            "one_ledger_row": before_ledger.get("count") == 1
            and after_ledger.get("count") == 1,
            "same_request_id": first.get("request_id")
            == replay.get("request_id")
            == after.get("request_id"),
        },
    }
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["checks"], indent=2))
    print(f"evidence: {output}")
    return 0 if all(result["checks"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
