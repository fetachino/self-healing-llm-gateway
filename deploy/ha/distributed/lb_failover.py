#!/usr/bin/env python3
"""Exercise the VIP-backed public entry point without pinning a guest.

HAProxy and keepalived run on both A and C. This harness finds the current
VRRP master, kills the active HAProxy or keepalived container, measures public
traffic through the VIP during the transition, and verifies the surviving
listener takes over. It does not make the VIP independent of the shared
physical host or of an external DNS/LB layer.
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
from deploy import LB_NODES, VIP, docker  # noqa: E402
from fence_test import ssh  # noqa: E402
from validate import Traffic, request_once, wait_ready  # noqa: E402


def now() -> str:
    return datetime.now(UTC).isoformat()


def vip_owner() -> str | None:
    for node in LB_NODES:
        result = ssh(
            node,
            f"ip -4 -o addr show dev eth1 | grep -q '{VIP}/' && echo yes || echo no",
            check=False,
            timeout=15,
        )
        if result.stdout.strip() == "yes":
            return node
    return None


def wait_owner(wanted: str | None, timeout: float = 60.0) -> dict[str, Any]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        owner = vip_owner()
        seen.append(owner or "none")
        if owner and owner != wanted:
            return {
                "ok": True,
                "owner": owner,
                "seconds": round(time.monotonic() - started, 2),
                "observations": seen[-20:],
            }
        time.sleep(1.0)
    return {
        "ok": False,
        "owner": vip_owner(),
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-20:],
    }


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


def drill(kind: str, timeout: float) -> dict[str, Any]:
    owner = vip_owner()
    if owner is None:
        return {"ok": False, "error": "no current VIP owner"}
    victim = f"{kind}-{owner[-1]}"
    traffic = Traffic()
    traffic.start()
    traffic_started = time.monotonic()
    time.sleep(2.0)
    failure_started = time.monotonic()
    stopped = docker(owner, "stop", victim, check=False)
    transition = wait_owner(owner, timeout)
    ready_started = time.monotonic()
    ready = wait_ready(timeout=timeout)
    ready_elapsed = round(time.monotonic() - ready_started, 2)
    ready_total_elapsed = round(time.monotonic() - failure_started, 2)
    time.sleep(5.0)
    records = traffic.finish()
    traffic_window = round(time.monotonic() - traffic_started, 2)
    restart = docker(owner, "start", victim, check=False)
    # Wait for the restarted container and for both keepalived peers to settle.
    time.sleep(5.0)
    recovered = wait_ready(timeout=timeout)
    return {
        "kind": kind,
        "owner_before": owner,
        "stopped": {
            "command": stopped.returncode,
            "stderr": stopped.stderr.strip()[-500:],
        },
        "transition": transition,
        "vip_ready": ready,
        "vip_ready_after_owner_seconds": ready_elapsed,
        "vip_ready_total_seconds": ready_total_elapsed,
        "traffic": summarize(records, traffic_window),
        "restart": {
            "command": restart.returncode,
            "stderr": restart.stderr.strip()[-500:],
        },
        "recovered": recovered,
        "owner_after": vip_owner(),
        "ok": bool(
            transition.get("ok")
            and ready.get("ok")
            and recovered.get("ok")
            and vip_owner() in LB_NODES
        ),
    }


def finish(evidence: dict[str, Any], out_dir: str, started: datetime) -> int:
    evidence["finished_at"] = now()
    out = ROOT / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"lb-failover-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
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
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args()
    started = datetime.now(UTC)
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "vip": VIP,
        "lb_nodes": list(LB_NODES),
        "topology": "active/passive keepalived + HAProxy on two guests; one physical Windows host",
        "before": {},
        "haproxy_failure": {},
        "keepalived_failure": {},
    }
    try:
        evidence["before"] = {
            "owner": vip_owner(),
            "request": request_once(
                idempotency_key=f"lb-before-{started.strftime('%Y%m%dT%H%M%SZ')}",
                text="lb before",
            ),
        }
        evidence["haproxy_failure"] = drill("haproxy", args.timeout)
        time.sleep(5.0)
        evidence["keepalived_failure"] = drill("keepalived", args.timeout)
        evidence["after"] = {
            "owner": vip_owner(),
            "request": request_once(
                idempotency_key=f"lb-after-{started.strftime('%Y%m%dT%H%M%SZ')}",
                text="lb after",
            ),
        }
        evidence["passed"] = bool(
            evidence["before"]["request"].get("ok")
            and evidence["haproxy_failure"].get("ok")
            and evidence["keepalived_failure"].get("ok")
            and evidence["after"]["request"].get("ok")
        )
    except Exception as exc:  # noqa: BLE001 - preserve failures
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-5000:]
    return finish(evidence, args.out, started)


if __name__ == "__main__":
    raise SystemExit(main())
