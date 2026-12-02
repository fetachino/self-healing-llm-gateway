#!/usr/bin/env python3
"""Fence an isolated former PostgreSQL primary through VirtualBox.

This drill is intentionally conservative: Patroni is paused before isolation so
a survivor cannot promote while the former primary is still alive. The host then
powers the VM off through VirtualBox, independent of the guest network. Only
after the VM is confirmed off is Patroni resumed and a replacement promoted.
The separate failure case leaves the cluster paused when fencing is unavailable;
it must not promote without a verified fence.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
import host_fence  # noqa: E402
from deploy import NODES, docker  # noqa: E402
from fence_test import boot_id, machine, ssh, status, wait_ssh  # noqa: E402
from validate import (  # noqa: E402
    pg_primary,
    pg_replica,
    pg_scalar,
    request_once,
    wait_ready,
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def patronictl(node: str, *args: str) -> subprocess.CompletedProcess[str]:
    return docker(
        node,
        "exec",
        f"patroni-{node[-1]}",
        "patronictl",
        "-c",
        "/config/patroni.yml",
        *args,
        check=False,
    )


def pause_cluster(node: str) -> dict[str, Any]:
    result = patronictl(node, "pause")
    return {
        "returncode": result.returncode,
        "stdout": result.stdout[-1000:],
        "stderr": result.stderr[-1000:],
    }


def resume_cluster(node: str) -> dict[str, Any]:
    result = patronictl(node, "resume")
    return {
        "returncode": result.returncode,
        "stdout": result.stdout[-1000:],
        "stderr": result.stderr[-1000:],
    }


def isolate(node: str) -> dict[str, Any]:
    commands = [
        "sudo iptables -I OUTPUT 1 -d 192.168.99.0/24 -j DROP",
        "sudo iptables -I INPUT 1 -s 192.168.99.0/24 -j DROP",
    ]
    result = {}
    for command in commands:
        proc = ssh(node, command, check=False, timeout=20)
        result[command] = {"returncode": proc.returncode, "stderr": proc.stderr[-500:]}
    return result


def remove_isolation(node: str) -> dict[str, Any]:
    commands = [
        "sudo iptables -D OUTPUT -d 192.168.99.0/24 -j DROP",
        "sudo iptables -D INPUT -s 192.168.99.0/24 -j DROP",
    ]
    result = {}
    for command in commands:
        proc = ssh(node, command, check=False, timeout=20)
        result[command] = {"returncode": proc.returncode, "stderr": proc.stderr[-500:]}
    return result


def wait_primary_change(old: str, timeout: float = 120.0) -> dict[str, Any]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        current = pg_primary()
        seen.append(current or "none")
        if current and current != old:
            return {
                "ok": True,
                "primary": current,
                "seconds": round(time.monotonic() - started, 2),
                "observations": seen[-30:],
            }
        time.sleep(1.0)
    return {
        "ok": False,
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-30:],
    }


def wait_primary_same(old: str, timeout: float = 35.0) -> dict[str, Any]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        current = pg_primary()
        seen.append(current or "none")
        time.sleep(1.0)
    return {
        "old": old,
        "primary_after_wait": pg_primary(),
        "unchanged": pg_primary() == old,
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-30:],
    }


def wait_no_replacement(old: str, timeout: float = 25.0) -> dict[str, Any]:
    started = time.monotonic()
    seen: list[str] = []
    while time.monotonic() - started < timeout:
        current = pg_primary()
        seen.append(current or "none")
        if current and current != old:
            return {
                "blocked": False,
                "unexpected_primary": current,
                "seconds": round(time.monotonic() - started, 2),
                "observations": seen[-20:],
            }
        time.sleep(1.0)
    return {
        "blocked": True,
        "seconds": round(time.monotonic() - started, 2),
        "observations": seen[-20:],
    }


def fence_host(node: str) -> dict[str, Any]:
    started = time.monotonic()
    result = host_fence.poweroff(node, timeout=45)
    wait = host_fence.wait_stopped(node, timeout=60)
    return {
        "poweroff": result,
        "wait": wait,
        "fenced": bool(wait.get("stopped")),
        "seconds": round(time.monotonic() - started, 2),
    }


def finish(evidence: dict[str, Any], out_dir: str, started: datetime) -> int:
    evidence["finished_at"] = now()
    out = ROOT / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"unreachable-fence-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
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
    parser.add_argument("--timeout", type=float, default=150.0)
    args = parser.parse_args()
    started = datetime.now(UTC)
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "topology": "three VirtualBox guests on one Windows host; host power control is independent of the guest data network but not of the physical host",
        "method": "pause Patroni; drop all IPv4 traffic to/from the 192.168.99.0/24 data network on the primary; VirtualBox controlvm poweroff; verify off; resume and promote",
        "before": {},
        "isolation": {},
        "fence": {},
        "after": {},
        "failure_gate": {},
    }
    old: str | None = None
    paused = False
    try:
        old = pg_primary()
        if old is None:
            raise RuntimeError("no PostgreSQL primary before fence drill")
        evidence["before"] = {
            "primary": old,
            "machine": status(old),
            "boot_id": boot_id(old),
            "patroni": patronictl(old, "list").stdout[-2000:],
        }
        evidence["before"]["request"] = request_once(
            idempotency_key=f"unreachable-before-{started.strftime('%Y%m%dT%H%M%SZ')}",
            text="unreachable before",
        )
        pause = pause_cluster(old)
        paused = True
        evidence["isolation"]["pause"] = pause
        docker(old, "stop", f"fence-{old[-1]}", check=False)
        evidence["isolation"]["iptables"] = isolate(old)
        evidence["isolation"]["started_at"] = now()
        evidence["fence"] = fence_host(old)
        if not evidence["fence"].get("fenced"):
            evidence["error"] = "host fence failed; refusing to resume or promote"
            return finish(evidence, args.out, started)
        evidence["isolation"]["powered_off_at"] = now()
        evidence["isolation"]["ssh_after_fence"] = wait_ssh(old, 5)
        survivor = next(node for node in NODES if node != old)
        resume = resume_cluster(survivor)
        paused = False
        evidence["after"]["resume"] = resume
        promoted = wait_primary_change(old, args.timeout)
        evidence["after"]["promotion"] = promoted
        if not promoted.get("ok"):
            evidence["error"] = "no replacement primary after verified fence"
            return finish(evidence, args.out, started)
        new_primary = str(promoted["primary"])
        evidence["after"]["new_primary"] = new_primary
        evidence["after"]["old_machine"] = status(old)
        evidence["after"]["old_ssh"] = wait_ssh(old, 5)
        ready = wait_ready(timeout=args.timeout)
        evidence["after"]["ready"] = ready
        key = f"unreachable-after-{started.strftime('%Y%m%dT%H%M%SZ')}"
        first = request_once(idempotency_key=key, text="unreachable after")
        second = request_once(idempotency_key=key, text="unreachable after")
        rows = (
            int(
                pg_scalar(
                    "SELECT count(*) FROM requests WHERE idempotency_key = $1", key
                )
            )
            if first.get("ok") and second.get("ok")
            else -1
        )
        evidence["after"]["idempotency"] = {
            "first": first,
            "replay": second,
            "rows": rows,
        }
        # Bring the old guest back and prove it rejoins as a replica.
        start = machine("start", old)
        ssh_ok, ssh_seconds = wait_ssh(old, 180)
        evidence["after"]["machine_start"] = {
            "returncode": start.returncode,
            "stderr": start.stderr[-500:],
        }
        evidence["after"]["ssh_ready"] = ssh_ok
        evidence["after"]["ssh_seconds"] = ssh_seconds
        replica_ok, replica_seconds = pg_replica(old, 180)
        evidence["after"]["rejoined_as_replica"] = replica_ok
        evidence["after"]["rejoin_seconds"] = replica_seconds
        evidence["after"]["isolation_cleanup"] = remove_isolation(old)
        docker(old, "start", f"fence-{old[-1]}", check=False)
        evidence["after"]["final_primary"] = pg_primary()
        evidence["passed"] = bool(
            evidence["fence"].get("fenced")
            and not evidence["after"]["old_ssh"][0]
            and promoted.get("ok")
            and new_primary != old
            and replica_ok
            and ready.get("ok")
            and rows == 1
        )

        # Failure gate: a paused cluster plus an unavailable fence must not
        # promote. This uses the current primary and restores it afterwards.
        gate_primary = pg_primary()
        gate_pause = pause_cluster(gate_primary) if gate_primary else {"returncode": 1}
        evidence["failure_gate"] = {
            "primary": gate_primary,
            "pause": gate_pause,
            "simulated_fence": {"fenced": False, "reason": "fencing API unavailable"},
        }
        if gate_primary:
            docker(gate_primary, "stop", f"fence-{gate_primary[-1]}", check=False)
            evidence["failure_gate"]["isolation"] = isolate(gate_primary)
            time.sleep(10.0)
            evidence["failure_gate"]["no_promotion"] = wait_no_replacement(
                gate_primary, 25
            )
            evidence["failure_gate"]["restore_isolation"] = remove_isolation(
                gate_primary
            )
            evidence["failure_gate"]["resume"] = resume_cluster(gate_primary)
            docker(gate_primary, "start", f"fence-{gate_primary[-1]}", check=False)
            evidence["failure_gate"]["final_primary"] = pg_primary()
            evidence["failure_gate"]["passed"] = bool(
                gate_pause.get("returncode") == 0
                and evidence["failure_gate"]["no_promotion"].get("blocked")
                and evidence["failure_gate"]["resume"].get("returncode") == 0
            )
        evidence["passed"] = bool(
            evidence.get("passed") and evidence["failure_gate"].get("passed")
        )
    except Exception as exc:  # noqa: BLE001 - preserve failed evidence
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-5000:]
    finally:
        if paused:
            try:
                resume_cluster(old or "shg-node-a")
            except Exception:  # noqa: BLE001
                pass
        if old and status(old).lower() == "running":
            try:
                remove_isolation(old)
                docker(old, "start", f"fence-{old[-1]}", check=False)
            except Exception:  # noqa: BLE001
                pass
        elif old:
            try:
                machine("start", old)
            except Exception:  # noqa: BLE001
                pass
    return finish(evidence, args.out, started)


if __name__ == "__main__":
    raise SystemExit(main())
