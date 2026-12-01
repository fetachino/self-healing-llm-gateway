"""Exercise a stale deferred-job lease through PostgreSQL leader promotion.

Single-host, multi-container simulation. The probe inserts a running job whose
worker lease expires after the promotion window, kills the Patroni leader, then
verifies that a surviving gateway recovers the lease and completes the job.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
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


def psql(peer: str, password: str, sql: str) -> subprocess.CompletedProcess[str]:
    return docker(
        "exec",
        "-e",
        f"PGPASSWORD={password}",
        container(peer),
        "psql",
        "-U",
        "gateway",
        "-d",
        "gateway",
        "-Atc",
        sql,
    )


def now() -> str:
    return datetime.now(UTC).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://localhost:9443")
    parser.add_argument("--output", required=True)
    parser.add_argument("--promotion-timeout", type=float, default=60.0)
    parser.add_argument("--completion-timeout", type=float, default=150.0)
    args = parser.parse_args()

    env = load_env()
    admin_key = os.environ.get("SHG_ADMIN_API_KEY") or env.get("SHG_ADMIN_API_KEY", "")
    password = os.environ.get("POSTGRES_PASSWORD") or env.get("POSTGRES_PASSWORD", "")
    if not admin_key or not password:
        raise SystemExit("SHG_ADMIN_API_KEY and POSTGRES_PASSWORD are required")

    graph = topology("patroni-a")
    old_leader = graph["leader"]
    if not old_leader:
        raise SystemExit(f"could not determine leader: {graph}")
    peer = "patroni-b" if old_leader == "patroni-a" else "patroni-a"

    stamp = int(time.time() * 1000)
    tenant_name = f"ha-queue-{stamp}"
    job_id = str(uuid.uuid4())
    key = f"ha-queue-{stamp}"
    events: list[dict[str, Any]] = []
    started = time.monotonic()

    with httpx.Client(verify=False, timeout=20.0) as client:
        tenant_response = client.post(
            f"{args.url}/api/admin/tenants",
            headers={"X-Admin-Key": admin_key},
            json={
                "name": tenant_name,
                "daily_budget_usd": None,
                "monthly_budget_usd": None,
            },
        )
        if tenant_response.status_code != 201:
            raise SystemExit(
                f"tenant create failed: {tenant_response.status_code} {tenant_response.text[:300]}"
            )
        tenant_id = tenant_response.json()["id"]
        key_response = client.post(
            f"{args.url}/api/admin/tenants/{tenant_id}/keys",
            headers={"X-Admin-Key": admin_key},
            json={"name": "queue-probe"},
        )
        if key_response.status_code != 201:
            raise SystemExit(
                f"key create failed: {key_response.status_code} {key_response.text[:300]}"
            )
        key_payload = key_response.json()
        api_key = key_payload["api_key"]
        api_key_id = key_payload["id"]

    payload = {
        "model": "fast-chat",
        "messages": [{"role": "user", "content": f"queue recovery {key}"}],
        "max_tokens": 8,
        "deferred": True,
    }
    payload_sql = json.dumps(payload).replace("'", "''")
    insert_sql = (
        "INSERT INTO queue_jobs (id, tenant_id, api_key_id, idempotency_key, state, payload, "
        "attempts, max_attempts, next_attempt_at, created_at, updated_at, request_id, "
        "lease_owner, lease_token, lease_expires_at) VALUES ("
        f"'{job_id}', '{tenant_id}', '{api_key_id}', '{key}', 'running', "
        f"'{payload_sql}'::json, 1, 3, now(), now(), now(), '{job_id}', "
        "'dead-worker', '00000000-0000-0000-0000-000000000000', "
        "now() + interval '45 seconds')"
    )
    inserted = psql(old_leader, password, insert_sql)
    events.append(
        {"event": "stale_job_inserted", "at": now(), "returncode": inserted.returncode}
    )
    if inserted.returncode != 0:
        raise SystemExit(f"insert failed: {inserted.stderr[:500]}")

    before = psql(
        old_leader,
        password,
        f"SELECT state, attempts, lease_owner FROM queue_jobs WHERE id = '{job_id}'",
    )
    events.append(
        {"event": "job_before_failure", "at": now(), "row": before.stdout.strip()}
    )
    events.append({"event": "killing_leader", "at": now(), "target": old_leader})
    killed = docker("kill", container(old_leader))
    events.append(
        {"event": "leader_killed", "at": now(), "returncode": killed.returncode}
    )

    promoted = None
    deadline = time.monotonic() + args.promotion_timeout
    while time.monotonic() < deadline:
        current = topology(peer)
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

    headers = {"Authorization": f"Bearer {api_key}"}
    final: dict[str, Any] = {}
    completion_deadline = time.monotonic() + args.completion_timeout
    while time.monotonic() < completion_deadline:
        status_code = None
        deferred_status = None
        try:
            with httpx.Client(verify=False, timeout=20.0) as client:
                response = client.get(
                    f"{args.url}/v1/deferred/{job_id}", headers=headers
                )
            status_code = response.status_code
            deferred_status = response.headers.get("X-Deferred-Status")
            body = (
                response.json()
                if response.headers.get("content-type", "").startswith(
                    "application/json"
                )
                else {}
            )
        except Exception as exc:  # noqa: BLE001 - record transport failure
            body = {"error": type(exc).__name__}
        final = {
            "status_code": status_code,
            "deferred_status": deferred_status,
            **body,
        }
        if deferred_status == "succeeded" or body.get("status") in {"dead", "failed"}:
            break
        time.sleep(2.0)

    row = psql(
        peer,
        password,
        "SELECT state, attempts, coalesce(last_error, ''), (response IS NOT NULL) "
        f"FROM queue_jobs WHERE id = '{job_id}'",
    )
    events.append(
        {"event": "job_after_promotion", "at": now(), "row": row.stdout.strip()}
    )
    duplicate = psql(
        peer,
        password,
        "SELECT count(*) FROM queue_jobs WHERE tenant_id = "
        f"'{tenant_id}' AND idempotency_key = '{key}'",
    )
    docker("start", container(old_leader))
    events.append({"event": "old_leader_restarted", "at": now()})

    row_parts = row.stdout.strip().split("|")
    job_state = row_parts[0] if row_parts else ""
    attempts = (
        int(row_parts[1]) if len(row_parts) > 1 and row_parts[1].isdigit() else None
    )
    has_response = len(row_parts) > 3 and row_parts[3] == "t"
    checks = {
        "job_inserted": inserted.returncode == 0,
        "promotion_observed": promoted is not None,
        "job_completed": job_state == "succeeded",
        "recovered_attempt": attempts is not None and attempts >= 2,
        "response_stored": has_response,
        "single_row": duplicate.stdout.strip() == "1",
    }
    result = {
        "generated_at": now(),
        "topology_scope": "single-host multi-container simulation; not production multi-host HA",
        "old_leader": old_leader,
        "new_leader": promoted,
        "job_id": job_id,
        "tenant_id": tenant_id,
        "idempotency_key": key,
        "final_status": final,
        "job_row": row.stdout.strip(),
        "events": events,
        "checks": checks,
    }
    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(checks, indent=2))
    print(f"evidence: {output}")
    return 0 if all(checks.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
