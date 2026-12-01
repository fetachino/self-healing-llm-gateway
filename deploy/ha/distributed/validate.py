#!/usr/bin/env python3
"""Independent-guest HA validation for the distributed lab.

All guests are VirtualBox VMs on one physical Windows host. They are separate
failure domains (separate kernels, Docker daemons and virtual NICs) but not
independent hardware or power. The report keeps that distinction explicit.

Raw samples and timings are written to docs/evidence; no secret is written.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import ssl
import statistics
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import redis

DIST = Path(__file__).resolve().parent
ROOT = DIST.parents[2]
sys.path.insert(0, str(DIST))
from deploy import NODES, docker, http_get, load_secrets  # noqa: E402

CERTS = DIST / ".generated" / "certs"
CA = CERTS / "ca.crt"
GATEWAY_CERT = CERTS / "gateway.crt"
GATEWAY_KEY = CERTS / "gateway.key"
LB = f"https://{NODES['shg-node-c']}:8443"
STATS = f"http://{NODES['shg-node-c']}:8404/stats;csv"
SECRETS = load_secrets()
AUTH = {"Authorization": f"Bearer {SECRETS['api_key']}"}
ADMIN = {"X-Admin-Key": SECRETS["admin_key"]}


def now() -> str:
    return datetime.now(UTC).isoformat()


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 2)


def distribution(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 2) if values else 0.0,
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 2) if values else 0.0,
    }


def client(**kwargs: Any) -> httpx.Client:
    return httpx.Client(
        verify=str(CA), timeout=httpx.Timeout(45.0, connect=5.0), **kwargs
    )


def payload(seed: str = "") -> dict[str, Any]:
    return {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": f"distributed validation {seed}"}],
        "max_tokens": 8,
        "temperature": 0,
    }


def request_once(
    *, idempotency_key: str | None = None, text: str = ""
) -> dict[str, Any]:
    headers = dict(AUTH)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    started = time.monotonic()
    try:
        with client() as c:
            response = c.post(
                f"{LB}/v1/chat/completions", headers=headers, json=payload(text)
            )
        return {
            "ok": response.status_code == 200,
            "status": response.status_code,
            "node": response.headers.get("x-gateway-node", ""),
            "replayed": response.headers.get("idempotency-replayed", ""),
            "request_id": response.headers.get("x-request-id", ""),
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
            "body": response.text[:300] if response.status_code != 200 else "",
        }
    except Exception as exc:  # noqa: BLE001 - transport failures are evidence
        return {
            "ok": False,
            "status": 0,
            "node": "",
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }


def load_requests(count: int, *, workers: int = 4) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        for item in range(index, count, workers):
            result = request_once(text=f"load-{item}-{uuid.uuid4()}")
            with lock:
                results.append(result)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


class Traffic:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.records: list[dict[str, Any]] = []
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _run(self) -> None:
        while not self.stop.is_set():
            record = request_once(text=f"failover-{uuid.uuid4()}")
            with self._lock:
                self.records.append(record)
            time.sleep(0.1)

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def finish(self) -> list[dict[str, Any]]:
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=10)
        with self._lock:
            return list(self.records)


def stats_status() -> dict[str, str]:
    response = httpx.get(STATS, timeout=5.0)
    response.raise_for_status()
    rows = list(csv.reader(io.StringIO(response.text)))
    header = [value.lstrip("# ").strip() for value in rows[0]]
    result: dict[str, str] = {}
    for row in rows[1:]:
        record = dict(zip(header, row))
        if record.get("pxname") == "gateways" and record.get("svname", "").startswith(
            "gateway-"
        ):
            result[record["svname"]] = record["status"]
    return result


def wait_status(server: str, wanted: str, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    last: dict[str, str] = {}
    while time.monotonic() - started < timeout:
        try:
            last = stats_status()
        except Exception as exc:  # noqa: BLE001
            last = {"error": f"{type(exc).__name__}: {exc}"}
        if last.get(server) == wanted:
            return {
                "server": server,
                "wanted": wanted,
                "seconds": round(time.monotonic() - started, 3),
                "status": last,
            }
        time.sleep(1.0)
    return {"server": server, "wanted": wanted, "timed_out": True, "status": last}


def wait_gateway(node: str, timeout: float = 240) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with client(cert=(str(GATEWAY_CERT), str(GATEWAY_KEY))) as c:
                if c.get(f"https://{NODES[node]}:8000/readyz").status_code == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2.0)
    return False


def pg_primary() -> str | None:
    for node in NODES:
        if http_get(f"http://{NODES[node]}:8008/primary")[0] == 200:
            return node
    return None


def wait_pg_primary(
    exclude: str | None = None, timeout: float = 120
) -> tuple[str | None, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        node = pg_primary()
        if node and node != exclude:
            return node, round(time.monotonic() - started, 3)
        time.sleep(1.0)
    return None, round(time.monotonic() - started, 3)


def pg_replica(node: str, timeout: float = 180) -> tuple[bool, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if http_get(f"http://{NODES[node]}:8008/replica")[0] == 200:
            return True, round(time.monotonic() - started, 3)
        time.sleep(1.0)
    return False, round(time.monotonic() - started, 3)


async def _pg_connection() -> asyncpg.Connection:
    context = ssl.create_default_context(cafile=str(CA))
    context.load_cert_chain(str(GATEWAY_CERT), str(GATEWAY_KEY))
    return await asyncpg.connect(
        host=NODES["shg-node-c"],
        port=5433,
        user="gateway",
        password=SECRETS["gateway_db"],
        database="gateway",
        ssl=context,
        timeout=10,
    )


def pg_scalar(sql: str, *params: Any) -> Any:
    async def run_query() -> Any:
        connection = await _pg_connection()
        try:
            return await connection.fetchval(sql, *params)
        finally:
            await connection.close()

    return asyncio.run(run_query())


def pg_execute(sql: str, *params: Any) -> str:
    async def run_execute() -> str:
        connection = await _pg_connection()
        try:
            return await connection.execute(sql, *params)
        finally:
            await connection.close()

    return asyncio.run(run_execute())


def redis_role(node: str) -> str:
    result = docker(
        node,
        "exec",
        "-e",
        f"REDISCLI_AUTH={SECRETS['redis']}",
        f"redis-{node[-1]}",
        "redis-cli",
        "--tls",
        "--cacert",
        "/certs/ca.crt",
        "--cert",
        "/certs/server.crt",
        "--key",
        "/certs/server.key",
        "-h",
        NODES[node],
        "-p",
        "6379",
        "ROLE",
    )
    return result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""


def redis_master() -> str | None:
    for node in NODES:
        try:
            if redis_role(node) == "master":
                return node
        except Exception:  # noqa: BLE001
            continue
    return None


def wait_redis_master(
    exclude: str | None = None, timeout: float = 120
) -> tuple[str | None, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        node = redis_master()
        if node and node != exclude:
            return node, round(time.monotonic() - started, 3)
        time.sleep(1.0)
    return None, round(time.monotonic() - started, 3)


def wait_ready(timeout: float = 180) -> dict[str, Any]:
    started = time.monotonic()
    last: Any = None
    while time.monotonic() - started < timeout:
        try:
            with client() as c:
                response = c.get(f"{LB}/readyz")
            last = {"status": response.status_code, "body": response.text[:300]}
            if response.status_code == 200:
                return {
                    "ok": True,
                    "seconds": round(time.monotonic() - started, 3),
                    **last,
                }
        except Exception as exc:  # noqa: BLE001
            last = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        time.sleep(1.0)
    return {"ok": False, "seconds": round(time.monotonic() - started, 3), "last": last}


def tls_probes() -> dict[str, Any]:
    result: dict[str, Any] = {}
    result["external_https"] = wait_ready(30)
    try:
        with httpx.Client(timeout=5.0) as c:
            plain = c.get(f"http://{NODES['shg-node-c']}:8443/healthz")
        result["external_plaintext"] = {"rejected": False, "status": plain.status_code}
    except Exception as exc:  # noqa: BLE001
        result["external_plaintext"] = {"rejected": True, "error": type(exc).__name__}
    try:
        with client() as c:
            response = c.get(f"https://{NODES['shg-node-a']}:8000/readyz")
        result["gateway_without_client_cert"] = {
            "rejected": False,
            "status": response.status_code,
        }
    except Exception as exc:  # noqa: BLE001
        result["gateway_without_client_cert"] = {
            "rejected": True,
            "error": type(exc).__name__,
        }
    try:
        with client(cert=(str(GATEWAY_CERT), str(GATEWAY_KEY))) as c:
            response = c.get(f"https://{NODES['shg-node-a']}:8000/readyz")
        result["gateway_with_client_cert"] = {
            "rejected": False,
            "status": response.status_code,
        }
    except Exception as exc:  # noqa: BLE001
        result["gateway_with_client_cert"] = {
            "rejected": True,
            "error": type(exc).__name__,
        }

    async def connect(*, with_client: bool) -> dict[str, Any]:
        context = ssl.create_default_context(cafile=str(CA))
        if with_client:
            context.load_cert_chain(str(GATEWAY_CERT), str(GATEWAY_KEY))
        try:
            connection = await asyncpg.connect(
                host=NODES["shg-node-c"],
                port=5433,
                user="gateway",
                password=SECRETS["gateway_db"],
                database="gateway",
                ssl=context,
                timeout=5,
            )
            try:
                return {
                    "connected": True,
                    "value": await connection.fetchval("SELECT 1"),
                }
            finally:
                await connection.close()
        except Exception as exc:  # noqa: BLE001
            return {"connected": False, "error": f"{type(exc).__name__}: {exc}"[:300]}

    result["postgres_via_haproxy_without_client_cert"] = asyncio.run(
        connect(with_client=False)
    )
    result["postgres_via_haproxy_with_client_cert"] = asyncio.run(
        connect(with_client=True)
    )

    def redis_probe(*, with_client: bool) -> dict[str, Any]:
        master = redis_master()
        if not master:
            return {"connected": False, "error": "no Redis master"}
        kwargs: dict[str, Any] = {
            "host": NODES[master],
            "port": 6379,
            "password": SECRETS["redis"],
            "ssl": True,
            "ssl_ca_certs": str(CA),
            "ssl_cert_reqs": "required",
            "ssl_check_hostname": True,
            "socket_timeout": 5,
        }
        if with_client:
            kwargs.update(
                ssl_certfile=str(CERTS / "server.crt"),
                ssl_keyfile=str(CERTS / "server.key"),
            )
        try:
            store = redis.Redis(**kwargs)
            return {"connected": True, "pong": store.ping()}
        except Exception as exc:  # noqa: BLE001
            return {"connected": False, "error": f"{type(exc).__name__}: {exc}"[:300]}

    result["redis_without_client_cert"] = redis_probe(with_client=False)
    result["redis_with_client_cert"] = redis_probe(with_client=True)
    return result


def gateway_removal() -> dict[str, Any]:
    baseline = load_requests(20)
    before = stats_status()
    docker("shg-node-a", "stop", "gateway-a")
    removed = wait_status("gateway-a", "DOWN", 60)
    during = load_requests(40)
    started_restart = time.monotonic()
    docker("shg-node-a", "start", "gateway-a")
    ready = wait_gateway("shg-node-a", 240)
    reentry = wait_status("gateway-a", "UP", 120)
    after = load_requests(20)
    return {
        "baseline": baseline,
        "before": before,
        "removed": removed,
        "during": during,
        "restart_ready": ready,
        "restart_ready_seconds": round(time.monotonic() - started_restart, 3),
        "reentry": reentry,
        "after": after,
        "after_status": stats_status(),
        "stop_to_down_seconds": removed.get("seconds"),
        "restart_to_up_seconds": reentry.get("seconds"),
    }


def pg_failover() -> dict[str, Any]:
    old = pg_primary()
    if not old:
        raise RuntimeError("no PostgreSQL primary")
    key = f"pg-durability-{uuid.uuid4()}"
    durable = request_once(idempotency_key=key, text="durable before failover")
    before_count = int(
        pg_scalar("SELECT count(*) FROM requests WHERE idempotency_key = $1", key)
    )
    traffic = Traffic()
    traffic.start()
    started = time.monotonic()
    docker(old, "stop", f"patroni-{old[-1]}")
    new, promotion_seconds = wait_pg_primary(exclude=old, timeout=120)
    ready = wait_ready(120)
    replay = request_once(idempotency_key=key, text="durable before failover")
    time.sleep(2)
    stopped = traffic.finish()
    after_count = (
        int(pg_scalar("SELECT count(*) FROM requests WHERE idempotency_key = $1", key))
        if new
        else -1
    )
    restart_ready = False
    rejoin_seconds = None
    if new:
        docker(old, "start", f"patroni-{old[-1]}")
        restart_ready, rejoin_seconds = pg_replica(old, 180)
    return {
        "old_primary": old,
        "new_primary": new,
        "promotion_seconds": promotion_seconds,
        "total_seconds": round(time.monotonic() - started, 3),
        "ready_after_promotion": ready,
        "durable_request": durable,
        "replay": replay,
        "idempotency_rows_before": before_count,
        "idempotency_rows_after": after_count,
        "idempotency_one_row": before_count == 1 and after_count == 1,
        "traffic": stopped,
        "traffic_success_rate": round(
            sum(1 for r in stopped if r["ok"]) / len(stopped), 4
        )
        if stopped
        else 0.0,
        "former_primary_ready": restart_ready,
        "former_primary_rejoin_seconds": rejoin_seconds,
    }


def redis_failover() -> dict[str, Any]:
    old = redis_master()
    if not old:
        raise RuntimeError("no Redis master")
    key = f"redis-durability-{uuid.uuid4()}"
    durable = request_once(idempotency_key=key, text="durable before redis failover")
    before_count = int(
        pg_scalar("SELECT count(*) FROM requests WHERE idempotency_key = $1", key)
    )
    traffic = Traffic()
    traffic.start()
    started = time.monotonic()
    docker(old, "stop", f"redis-{old[-1]}")
    new, promotion_seconds = wait_redis_master(exclude=old, timeout=120)
    ready = wait_ready(120)
    replay = request_once(idempotency_key=key, text="durable before redis failover")
    time.sleep(2)
    stopped = traffic.finish()
    primary = pg_primary()
    after_count = (
        int(pg_scalar("SELECT count(*) FROM requests WHERE idempotency_key = $1", key))
        if primary
        else -1
    )
    rejoin_role = ""
    if new:
        docker(old, "start", f"redis-{old[-1]}")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                rejoin_role = redis_role(old)
            except Exception:  # noqa: BLE001
                rejoin_role = ""
            if rejoin_role == "slave":
                break
            time.sleep(1.0)
    return {
        "old_master": old,
        "new_master": new,
        "promotion_seconds": promotion_seconds,
        "total_seconds": round(time.monotonic() - started, 3),
        "ready_after_promotion": ready,
        "durable_request": durable,
        "replay": replay,
        "idempotency_rows_before": before_count,
        "idempotency_rows_after": after_count,
        "idempotency_one_row": before_count == 1 and after_count == 1,
        "traffic": stopped,
        "traffic_success_rate": round(
            sum(1 for r in stopped if r["ok"]) / len(stopped), 4
        )
        if stopped
        else 0.0,
        "former_master_role": rejoin_role,
    }


def queue_recovery() -> dict[str, Any]:
    primary = pg_primary()
    if not primary:
        raise RuntimeError("no PostgreSQL primary")
    stamp = int(time.time() * 1000)
    with client() as c:
        tenant_response = c.post(
            f"{LB}/api/admin/tenants",
            headers=ADMIN,
            json={
                "name": f"ha-queue-{stamp}",
                "daily_budget_usd": None,
                "monthly_budget_usd": None,
            },
        )
        if tenant_response.status_code != 201:
            raise RuntimeError(
                f"tenant create: {tenant_response.status_code} {tenant_response.text[:300]}"
            )
        tenant_id = tenant_response.json()["id"]
        key_response = c.post(
            f"{LB}/api/admin/tenants/{tenant_id}/keys",
            headers=ADMIN,
            json={"name": "queue-probe"},
        )
        if key_response.status_code != 201:
            raise RuntimeError(
                f"key create: {key_response.status_code} {key_response.text[:300]}"
            )
        key_payload = key_response.json()
    api_key = key_payload["api_key"]
    api_key_id = key_payload["id"]
    job_id = str(uuid.uuid4())
    key = f"ha-queue-{stamp}"
    body = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": f"queue recovery {key}"}],
        "max_tokens": 8,
        "deferred": True,
    }
    inserted = pg_execute(
        "INSERT INTO queue_jobs (id, tenant_id, api_key_id, idempotency_key, state, payload, "
        "attempts, max_attempts, next_attempt_at, created_at, updated_at, request_id, "
        "lease_owner, lease_token, lease_expires_at) VALUES ("
        "$1, $2, $3, $4, 'running', $5::json, 1, 3, now(), now(), now(), $1, "
        "'dead-worker', '00000000-0000-0000-0000-000000000000', now() + interval '45 seconds')",
        job_id,
        tenant_id,
        api_key_id,
        key,
        json.dumps(body),
    )
    started = time.monotonic()
    final: dict[str, Any] = {}
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        with client() as c:
            response = c.get(
                f"{LB}/v1/deferred/{job_id}",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        final = {
            "status": response.status_code,
            "deferred_status": response.headers.get("x-deferred-status"),
        }
        if final["deferred_status"] == "succeeded":
            break
        if response.status_code in (200, 202) and response.headers.get(
            "x-deferred-status"
        ) in {"dead", "failed"}:
            break
        time.sleep(2.0)
    row = pg_scalar(
        "SELECT state || ',' || attempts || ',' || (response IS NOT NULL)::text FROM queue_jobs WHERE id = $1",
        job_id,
    )
    duplicate = int(
        pg_scalar(
            "SELECT count(*) FROM queue_jobs WHERE tenant_id = $1 AND idempotency_key = $2",
            tenant_id,
            key,
        )
    )
    return {
        "primary": primary,
        "inserted_stdout": inserted,
        "completion_seconds": round(time.monotonic() - started, 3),
        "final": final,
        "row": row,
        "duplicate_rows": duplicate,
        "passed": final.get("deferred_status") == "succeeded" and duplicate == 1,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="")
    parser.add_argument("--skip-queue", action="store_true")
    args = parser.parse_args()
    started = datetime.now(UTC)
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "topology": "three VirtualBox guests on one Windows host; separate failure domains, not independent hardware/power",
        "endpoints": {"load_balancer": LB, "nodes": NODES},
        "tls": {},
        "gateway_removal": {},
        "postgres_failover": {},
        "redis_failover": {},
    }
    evidence["initial_ready"] = wait_ready(60)
    evidence["initial_status"] = stats_status()
    evidence["tls"] = tls_probes()
    evidence["gateway_removal"] = gateway_removal()
    evidence["postgres_failover"] = pg_failover()
    evidence["redis_failover"] = redis_failover()
    if not args.skip_queue:
        evidence["queue_recovery"] = queue_recovery()
    evidence["finished_at"] = now()
    evidence["elapsed_seconds"] = round(
        (datetime.now(UTC) - started).total_seconds(), 3
    )
    output = (
        Path(args.output)
        if args.output
        else ROOT
        / "docs"
        / "evidence"
        / f"ha-distributed-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {
                "evidence": str(output),
                "tls": {
                    k: v.get("rejected") if isinstance(v, dict) else None
                    for k, v in evidence["tls"].items()
                },
                "gateway_down_seconds": evidence["gateway_removal"].get(
                    "stop_to_down_seconds"
                ),
                "gateway_up_seconds": evidence["gateway_removal"].get(
                    "restart_to_up_seconds"
                ),
                "pg_promotion_seconds": evidence["postgres_failover"].get(
                    "promotion_seconds"
                ),
                "pg_former_rejoin_seconds": evidence["postgres_failover"].get(
                    "former_primary_rejoin_seconds"
                ),
                "redis_promotion_seconds": evidence["redis_failover"].get(
                    "promotion_seconds"
                ),
                "queue_passed": evidence.get("queue_recovery", {}).get("passed"),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
