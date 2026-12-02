#!/usr/bin/env python3
"""Redis Sentinel quorum-loss and recovery drill for the distributed lab.

The lab uses quorum 2 and three Sentinels. This harness deliberately removes
two Sentinels while the master is healthy, then removes the master as well.
It records the no-failover outcome, client/API impact, and the recovery path
after quorum is restored. Redis replication is asynchronous, so the evidence
never claims RPO=0.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import NODES, docker  # noqa: E402
from validate import (  # noqa: E402
    SECRETS,
    Traffic,
    pg_scalar,
    redis_master,
    redis_role,
    request_once,
    wait_ready,
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def redis_cli(node: str, *args: str, sentinel: bool = False) -> dict[str, Any]:
    port = "26379" if sentinel else "6379"
    password = SECRETS["sentinel"] if sentinel else SECRETS["redis"]
    result = docker(
        node,
        "exec",
        f"redis-{node[-1]}" if not sentinel else f"sentinel-{node[-1]}",
        "redis-cli",
        "-p",
        port,
        "--tls",
        "--cacert",
        "/certs/ca.crt",
        "--cert",
        "/certs/server.crt",
        "--key",
        "/certs/server.key",
        "-a",
        password,
        *args,
        check=False,
    )
    return {
        "returncode": result.returncode,
        "stdout": result.stdout.strip()[:1000],
        "stderr": result.stderr.strip()[:1000],
    }


def sentinel_state() -> dict[str, Any]:
    states = {}
    for node in NODES:
        probe = redis_cli(node, "sentinel", "masters", sentinel=True)
        quorum = redis_cli(node, "sentinel", "ckquorum", "shg-master", sentinel=True)
        states[node] = {"masters": probe, "quorum": quorum}
    return states


def wait_quorum(wanted: bool, timeout: float = 60.0) -> dict[str, Any]:
    started = time.monotonic()
    last: dict[str, Any] = {}
    while time.monotonic() - started < timeout:
        last = sentinel_state()
        oks = [
            value["quorum"].get("returncode") == 0
            and "OK" in value["quorum"].get("stdout", "").upper()
            for value in last.values()
        ]
        if any(oks) if wanted else not any(oks):
            return {
                "ok": True,
                "seconds": round(time.monotonic() - started, 2),
                "state": last,
            }
        time.sleep(1.0)
    return {"ok": False, "seconds": round(time.monotonic() - started, 2), "state": last}


def wait_role(node: str, wanted: str, timeout: float = 120.0) -> dict[str, Any]:
    started = time.monotonic()
    last = ""
    while time.monotonic() - started < timeout:
        try:
            last = redis_role(node)
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"[:200]
        if last == wanted:
            return {
                "ok": True,
                "role": last,
                "seconds": round(time.monotonic() - started, 2),
            }
        time.sleep(1.0)
    return {"ok": False, "role": last, "seconds": round(time.monotonic() - started, 2)}


def traffic_around(action, seconds: float = 20.0) -> dict[str, Any]:
    traffic = Traffic()
    traffic.start()
    time.sleep(2.0)
    started = time.monotonic()
    action()
    time.sleep(seconds)
    records = traffic.finish()
    return summarize(records, round(time.monotonic() - started, 2))


def summarize(records: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
    latencies = [record["latency_ms"] for record in records]
    ordered = sorted(latencies)
    status: dict[str, int] = {}
    for record in records:
        key = str(record.get("status", 0))
        status[key] = status.get(key, 0) + 1
    return {
        "requests": len(records),
        "success": sum(1 for record in records if record.get("ok")),
        "failure": sum(1 for record in records if not record.get("ok")),
        "status": status,
        "latency_ms": {
            "p50": ordered[len(ordered) // 2] if ordered else 0,
            "p95": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
            if ordered
            else 0,
            "p99": ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
            if ordered
            else 0,
            "max": max(ordered) if ordered else 0,
        },
        "window_seconds": seconds,
        "errors": [
            record.get("error", "") for record in records if record.get("error")
        ][:10],
    }


def finish(evidence: dict[str, Any], out_dir: str, started: datetime) -> int:
    evidence["finished_at"] = now()
    out = ROOT / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"sentinel-quorum-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": evidence.get("passed", False), "evidence": str(path)}, indent=2
        )
    )
    return 0 if evidence.get("passed") else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    args = parser.parse_args()
    started = datetime.now(UTC)
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "topology": "three VirtualBox guests on one Windows host; separate guests, shared physical failure domain",
        "quorum": 2,
        "durability": "Redis asynchronous replication; no RPO=0 claim",
        "before": {},
        "scenario_a": {},
        "scenario_b": {},
        "recovery": {},
    }
    stopped_sentinels: list[str] = []
    stopped_master: str | None = None
    try:
        master = redis_master()
        evidence["before"] = {
            "master": master,
            "roles": {node: redis_role(node) for node in NODES},
            "sentinels": sentinel_state(),
            "queue_jobs": int(pg_scalar("SELECT count(*) FROM queue_jobs")),
        }
        if master is None:
            raise RuntimeError("no Redis master before drill")
        candidates = [node for node in NODES if node != master][:2]
        # Two Sentinels are stopped; one remains, below the quorum of two.
        for node in candidates:
            docker(node, "stop", f"sentinel-{node[-1]}")
            stopped_sentinels.append(node)
        evidence["scenario_a"]["quorum"] = wait_quorum(False, 30)
        evidence["scenario_a"]["master_still_healthy"] = wait_role(master, "master", 10)
        evidence["scenario_a"]["traffic"] = traffic_around(lambda: None, 10)
        evidence["scenario_a"]["master_after"] = redis_master()

        # Scenario B: lose the master while quorum is already absent. No
        # Sentinel should be able to promote a replica.
        docker(master, "stop", f"redis-{master[-1]}")
        stopped_master = master
        evidence["scenario_b"]["started_at"] = now()
        evidence["scenario_b"]["promotion_blocked"] = wait_master_unchanged(master, 25)
        evidence["scenario_b"]["traffic"] = traffic_around(lambda: None, 15)
        evidence["scenario_b"]["roles_while_down"] = {
            node: redis_role(node) for node in NODES if node != master
        }

        # Restore Sentinels before the old master so the survivors can elect a
        # replica without the old master immediately reclaiming the role.
        restore_started = time.monotonic()
        for node in stopped_sentinels:
            docker(node, "start", f"sentinel-{node[-1]}")
        stopped_sentinels.clear()
        evidence["recovery"]["quorum"] = wait_quorum(True, 60)
        new_master, promoted = wait_new_master(master, 90)
        evidence["recovery"]["new_master"] = new_master
        evidence["recovery"]["promotion"] = promoted
        if stopped_master:
            docker(stopped_master, "start", f"redis-{stopped_master[-1]}")
            evidence["recovery"]["old_master_rejoin"] = wait_role(
                stopped_master, "slave", 120
            )
        ready = wait_ready(timeout=180)
        evidence["recovery"]["gateway_ready"] = ready
        evidence["recovery"]["seconds"] = round(time.monotonic() - restore_started, 2)
        evidence["recovery"]["traffic"] = traffic_around(lambda: None, 15)
        evidence["recovery"]["queue_jobs"] = int(
            pg_scalar("SELECT count(*) FROM queue_jobs")
        )
        key = f"sentinel-quorum-{started.strftime('%Y%m%dT%H%M%SZ')}"
        first = request_once(idempotency_key=key, text="sentinel quorum recovery")
        second = request_once(idempotency_key=key, text="sentinel quorum recovery")
        rows = (
            int(
                pg_scalar(
                    "SELECT count(*) FROM requests WHERE idempotency_key = $1", key
                )
            )
            if first.get("ok") and second.get("ok")
            else -1
        )
        evidence["recovery"]["idempotency"] = {
            "first": first,
            "replay": second,
            "rows": rows,
        }
        evidence["passed"] = bool(
            evidence["scenario_a"].get("master_still_healthy", {}).get("ok")
            and evidence["scenario_a"].get("master_after") == master
            and evidence["scenario_b"].get("promotion_blocked", {}).get("blocked")
            and new_master is not None
            and new_master != master
            and evidence["recovery"].get("quorum", {}).get("ok")
            and evidence["recovery"].get("old_master_rejoin", {}).get("ok")
            and ready.get("ok")
            and rows == 1
        )
    except Exception as exc:  # noqa: BLE001 - preserve failed drills
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-5000:]
    finally:
        for node in stopped_sentinels:
            docker(node, "start", f"sentinel-{node[-1]}", check=False)
        if stopped_master:
            docker(stopped_master, "start", f"redis-{stopped_master[-1]}", check=False)
    return finish(evidence, args.out, started)


def wait_master_unchanged(old_master: str, timeout: float = 25.0) -> dict[str, Any]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        current = redis_master()
        seen.append(current or "none")
        if current and current != old_master:
            return {
                "blocked": False,
                "unexpected_master": current,
                "seconds": round(time.monotonic() - started, 2),
                "observations": seen[-20:],
            }
        time.sleep(1.0)
    return {
        "blocked": True,
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-20:],
    }


def wait_new_master(
    old_master: str, timeout: float = 90.0
) -> tuple[str | None, dict[str, Any]]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        current = redis_master()
        seen.append(current or "none")
        if current and current != old_master:
            return current, {
                "ok": True,
                "seconds": round(time.monotonic() - started, 2),
                "observations": seen[-20:],
            }
        time.sleep(1.0)
    return None, {
        "ok": False,
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-20:],
    }


if __name__ == "__main__":
    raise SystemExit(main())
