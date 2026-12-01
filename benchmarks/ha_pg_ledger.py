"""Verify a committed request row survives PostgreSQL leader promotion.

Single-host, multi-container simulation. The probe kills the current Patroni
leader only after the API acknowledged the request, then checks the new leader.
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
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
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


def topology(peer: str) -> dict[str, Any]:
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
        if not line.startswith("["):
            continue
        try:
            rows = json.loads(line)
        except json.JSONDecodeError:
            continue
    return {
        "rows": rows,
        "leader": next(
            (row.get("Member") for row in rows if row.get("Role") == "Leader"), None
        ),
        "error": proc.stderr.strip()[-400:],
    }


def query_ledger(key: str, password: str, peer: str) -> dict[str, Any]:
    current = topology(peer)
    leader = current["leader"]
    if not leader:
        return {"error": "no leader", "topology": current}
    sql = (
        "SELECT count(*), coalesce(string_agg(id, ','), ''), "
        "coalesce(string_agg(status, ','), '') FROM requests "
        f"WHERE idempotency_key = '{key}'"
    )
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
    parts = proc.stdout.strip().split("|", 2)
    return {
        "leader": leader,
        "count": int(parts[0]) if parts and parts[0].isdigit() else None,
        "ids": parts[1].split(",") if len(parts) > 1 and parts[1] else [],
        "statuses": parts[2].split(",") if len(parts) > 2 and parts[2] else [],
        "stderr": proc.stderr.strip()[-400:],
    }


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://localhost:9443")
    parser.add_argument("--output", required=True)
    parser.add_argument("--promotion-timeout", type=float, default=60.0)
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

    before_topology = topology("patroni-b")
    old_leader = before_topology["leader"]
    if not old_leader:
        raise SystemExit(f"could not determine leader: {before_topology}")

    pg_peer = "patroni-b" if old_leader == "patroni-a" else "patroni-a"
    key = f"ha-pg-ledger-{int(time.time() * 1000)}"
    body = {
        "model": "fast-chat",
        "messages": [{"role": "user", "content": f"ledger durability {key}"}],
        "max_tokens": 8,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Idempotency-Key": key}
    events: list[dict[str, Any]] = []
    started = time.monotonic()

    with httpx.Client(verify=False, timeout=15.0) as client:
        response = client.post(
            f"{args.url}/v1/chat/completions", headers=headers, json=body
        )
    events.append(
        {"event": "request_acknowledged", "at": now(), "status": response.status_code}
    )
    if response.status_code != 200:
        result = {
            "error": "request was not acknowledged",
            "status": response.status_code,
            "body": response.text[:500],
        }
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return 2
    payload = response.json()
    request_id = ((payload.get("gateway") or {}).get("request_id")) or None
    events.append(
        {
            "event": "ledger_before_failure",
            "at": now(),
            **query_ledger(key, password, pg_peer),
        }
    )
    events.append({"event": "killing_leader", "at": now(), "target": old_leader})
    kill = docker("kill", container(old_leader))
    events.append(
        {"event": "leader_killed", "at": now(), "returncode": kill.returncode}
    )

    promoted = None
    deadline = time.monotonic() + args.promotion_timeout
    while time.monotonic() < deadline:
        current = topology(pg_peer)
        if current["leader"] and current["leader"] != old_leader:
            promoted = current["leader"]
            events.append(
                {
                    "event": "new_leader_observed",
                    "at": now(),
                    "leader": promoted,
                    "elapsed_s": round(time.monotonic() - started, 3),
                }
            )
            break
        time.sleep(1.0)

    recovered_ledger = query_ledger(key, password, pg_peer)
    events.append({"event": "ledger_after_promotion", "at": now(), **recovered_ledger})
    replay = None
    try:
        with httpx.Client(verify=False, timeout=15.0) as client:
            replay_response = client.post(
                f"{args.url}/v1/chat/completions", headers=headers, json=body
            )
        replay = {
            "status": replay_response.status_code,
            "replayed": replay_response.headers.get("Idempotency-Replayed"),
            "request_id": (
                ((replay_response.json().get("gateway") or {}).get("request_id"))
                if replay_response.status_code == 200
                else None
            ),
        }
    except Exception as exc:  # noqa: BLE001 - record transport failure
        replay = {"error": type(exc).__name__}
    events.append({"event": "replay_after_promotion", "at": now(), **(replay or {})})

    docker("start", container(old_leader))
    events.append({"event": "old_leader_restarted", "at": now()})

    result = {
        "generated_at": now(),
        "topology_scope": "single-host multi-container simulation; not production multi-host HA",
        "old_leader": old_leader,
        "new_leader": promoted,
        "idempotency_key": key,
        "request_id": request_id,
        "request_status": response.status_code,
        "ledger_before": next(
            e for e in events if e["event"] == "ledger_before_failure"
        ),
        "ledger_after": recovered_ledger,
        "replay": replay,
        "events": events,
        "checks": {
            "acknowledged": response.status_code == 200,
            "promotion_observed": promoted is not None,
            "row_survived": recovered_ledger.get("count") == 1,
            "same_row_id": recovered_ledger.get("ids") == [request_id]
            if request_id
            else False,
            "replay_header": bool(replay and replay.get("replayed") == "true"),
        },
    }
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["checks"], indent=2))
    print(f"evidence: {output}")
    return 0 if all(result["checks"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
