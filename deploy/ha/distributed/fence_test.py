#!/usr/bin/env python3
"""Explicit node-fencing drill for the distributed lab.

This is a destructive lab test: it blocks etcd on one guest and waits for the
privileged fence container to reset or power off that guest. It is not a
replacement for a managed power controller; it proves the lab's
STONITH-equivalent path and the cluster's ability to continue on the surviving
guests. The harness records whether the guest stopped or rebooted: a forced
reboot also discards the old primary's in-memory state and is fencing, but it is
not the same guarantee as a power controller that keeps the node off.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import DM, NODES, ensure_certs, http_get, https_get  # noqa: E402
from validate import pg_primary, pg_scalar, request_once, wait_ready  # noqa: E402


def now() -> str:
    return datetime.now(UTC).isoformat()


def machine(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(DM), *args], cwd=ROOT, capture_output=True, text=True, timeout=300
    )


def ssh(
    node: str, command: str, *, check: bool = True, timeout: float = 90
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(DM), "ssh", node, command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"{node}: {command}\n{result.stderr[-1000:]}")
    return result


def status(node: str) -> str:
    return machine("status", node).stdout.strip()


def boot_id(node: str) -> str:
    result = ssh(node, "cat /proc/sys/kernel/random/boot_id", check=False, timeout=15)
    return result.stdout.strip() if result.returncode == 0 else ""


def wait_fence(node: str, before_boot_id: str, timeout: float) -> dict[str, object]:
    started = time.monotonic()
    observed: list[str] = []
    stopped = False
    rebooted = False
    while time.monotonic() - started < timeout:
        current = status(node)
        current_boot = boot_id(node) if current.lower() == "running" else ""
        observed.append(
            f"{round(time.monotonic() - started, 2)}s:{current}:{current_boot[:8]}"
        )
        if current.lower() == "stopped":
            stopped = True
            break
        if current_boot and current_boot != before_boot_id:
            rebooted = True
            break
        time.sleep(2.0)
    return {
        "fenced": stopped or rebooted,
        "stopped": stopped,
        "rebooted": rebooted,
        "seconds": round(time.monotonic() - started, 2),
        "observations": observed[-30:],
    }


def wait_ssh(node: str, timeout: float) -> tuple[bool, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if (
            status(node).lower() == "running"
            and ssh(node, "true", check=False, timeout=15).returncode == 0
        ):
            return True, round(time.monotonic() - started, 2)
        time.sleep(3.0)
    return False, round(time.monotonic() - started, 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--node", default="shg-node-a")
    parser.add_argument("--out", default="docs/evidence")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args()
    started = datetime.now(UTC)
    certs = ensure_certs()
    evidence: dict[str, object] = {
        "started_at": started.isoformat(),
        "node": args.node,
        "topology": "three VirtualBox guests on one Windows host; separate failure domains, not independent hardware/power",
        "method": "block outbound etcd port 2379 on the guest; privileged host-PID fence container must reset or power off the guest after consecutive failed etcd probes",
        "fence_mechanism": "privileged redis:7-alpine with --pid=host running /fence.sh; poweroff -f",
        "before": {},
        "fence": {},
        "after": {},
    }
    durable_key = f"fence-durability-{started.strftime('%Y%m%dT%H%M%SZ')}"
    evidence["durable_request"] = request_once(
        idempotency_key=durable_key, text="durable before explicit fence"
    )
    evidence["before"] = {
        "primary": pg_primary(),
        "machine": status(args.node),
        "boot_id": boot_id(args.node),
        "requests": pg_scalar(
            "SELECT count(*) FROM requests WHERE idempotency_key = $1", durable_key
        ),
        "lb_ready": wait_ready(30),
    }
    evidence["fence"]["rule"] = "sudo iptables -I OUTPUT -p tcp --dport 2379 -j DROP"
    install = ssh(
        args.node, "sudo iptables -I OUTPUT -p tcp --dport 2379 -j DROP", check=False
    )
    evidence["fence"]["install_returncode"] = install.returncode
    evidence["fence"]["install_stderr"] = install.stderr[-1000:]
    if install.returncode != 0:
        evidence["passed"] = False
        evidence["error"] = "could not install the etcd blackhole rule"
    else:
        result = wait_fence(args.node, str(evidence["before"]["boot_id"]), args.timeout)
        evidence["fence"].update(result)
        if not result["fenced"]:
            cleanup = ssh(
                args.node,
                "sudo iptables -D OUTPUT -p tcp --dport 2379 -j DROP",
                check=False,
            )
            evidence["fence"]["cleanup_returncode"] = cleanup.returncode
            evidence["passed"] = False
            evidence["error"] = (
                "guest was neither stopped nor rebooted before timeout; rule removed"
            )
        else:
            new_primary = None
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                new_primary = pg_primary()
                if new_primary:
                    break
                time.sleep(1.0)
            evidence["after"]["primary_while_fenced"] = new_primary
            evidence["after"]["lb_ready_while_fenced"] = wait_ready(60)
            evidence["after"]["replay"] = request_once(
                idempotency_key=durable_key, text="durable before explicit fence"
            )
            evidence["after"]["rows_after"] = pg_scalar(
                "SELECT count(*) FROM requests WHERE idempotency_key = $1", durable_key
            )
            evidence["after"]["idempotency_one_row"] = (
                evidence["after"]["rows_after"] == 1
            )
            started_restart = time.monotonic()
            if status(args.node).lower() != "running":
                start = machine("start", args.node)
                evidence["after"]["start_returncode"] = start.returncode
                evidence["after"]["start_stderr"] = start.stderr[-1000:]
            ssh_ready, ssh_seconds = wait_ssh(args.node, 180)
            evidence["after"]["ssh_ready"] = ssh_ready
            evidence["after"]["ssh_seconds"] = ssh_seconds
            if ssh_ready:
                # On a full stop the rule is gone after the next boot; remove it defensively.
                cleanup = ssh(
                    args.node,
                    "sudo iptables -D OUTPUT -p tcp --dport 2379 -j DROP",
                    check=False,
                )
                evidence["after"]["cleanup_returncode"] = cleanup.returncode
                gateway = False
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline:
                    try:
                        if (
                            https_get(
                                f"https://{NODES[args.node]}:8000/readyz",
                                certs,
                                timeout=10,
                            )[0]
                            == 200
                        ):
                            gateway = True
                            break
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(3.0)
                evidence["after"]["gateway_ready"] = gateway
                patroni_ok = False
                deadline = time.monotonic() + 180
                while time.monotonic() < deadline:
                    if (
                        http_get(f"http://{NODES[args.node]}:8008/replica")[0] == 200
                        or http_get(f"http://{NODES[args.node]}:8008/primary")[0] == 200
                    ):
                        patroni_ok = True
                        break
                    time.sleep(2.0)
                evidence["after"]["patroni_member_ready"] = patroni_ok
            evidence["after"]["restart_seconds"] = round(
                time.monotonic() - started_restart, 2
            )
            evidence["passed"] = bool(
                evidence["after"].get("idempotency_one_row")
                and evidence["after"].get("lb_ready_while_fenced", {}).get("ok")
                and evidence["after"].get("ssh_ready")
                and evidence["after"].get("gateway_ready")
                and evidence["after"].get("patroni_member_ready")
            )
    evidence["finished_at"] = now()
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"fence-distributed-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": evidence.get("passed", False), "evidence": str(path)}, indent=2
        )
    )
    return 0 if evidence.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
