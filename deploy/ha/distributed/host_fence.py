#!/usr/bin/env python3
"""Host-side VirtualBox fencing interface for the distributed lab.

This is the lab hypervisor management path. It is deliberately separate from
the guests Docker/etcd network: a guest can lose every data-network packet and
the Windows host can still power it off. It is still not a production IPMI,
Redfish or cloud-instance stop API, and all guests share this one host, so it
does not create independent power failure domains.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ALLOWED_NODES = ("shg-node-a", "shg-node-b", "shg-node-c")
DEFAULT_VBOXMANAGE = Path(r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe")


def now() -> str:
    return datetime.now(UTC).isoformat()


def vboxmanage() -> str:
    configured = os.environ.get("SHG_VBOXMANAGE")
    candidate = Path(configured) if configured else DEFAULT_VBOXMANAGE
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("VBoxManage")
    if found:
        return found
    raise FileNotFoundError(
        "VBoxManage not found; set SHG_VBOXMANAGE to the hypervisor CLI"
    )


def check_node(node: str) -> str:
    if node not in ALLOWED_NODES:
        raise ValueError(f"refusing to fence unexpected VM {node!r}")
    return node


def run_vbox(*args: str, timeout: float = 30.0) -> dict[str, Any]:
    started = time.monotonic()
    try:
        result = subprocess.run(
            [vboxmanage(), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": result.stdout[-20000:],
            "stderr": result.stderr[-2000:],
            "seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "timeout": True,
            "error": f"VBoxManage timed out after {timeout}s",
            "seconds": round(time.monotonic() - started, 3),
            "stdout": (exc.stdout or "")[-1000:] if exc.stdout else "",
            "stderr": (exc.stderr or "")[-1000:] if exc.stderr else "",
        }


def status(node: str) -> dict[str, Any]:
    node = check_node(node)
    result = run_vbox("showvminfo", node, "--machinereadable")
    state = "unknown"
    for line in result.get("stdout", "").splitlines():
        if line.startswith("VMState="):
            state = line.split("=", 1)[1].strip('"')
    return {"node": node, "state": state, **result}


def poweroff(node: str, *, timeout: float = 30.0) -> dict[str, Any]:
    node = check_node(node)
    before = status(node)
    result = run_vbox("controlvm", node, "poweroff", timeout=timeout)
    return {
        "node": node,
        "interface": "VirtualBox controlvm poweroff",
        "before": before.get("state"),
        "command": result,
    }


def wait_stopped(node: str, timeout: float = 60.0) -> dict[str, Any]:
    node = check_node(node)
    started = time.monotonic()
    observations: list[dict[str, Any]] = []
    while time.monotonic() - started < timeout:
        current = status(node)
        observations.append(
            {
                "elapsed_s": round(time.monotonic() - started, 2),
                "state": current.get("state"),
            }
        )
        if current.get("state") == "poweroff":
            return {
                "stopped": True,
                "seconds": round(time.monotonic() - started, 2),
                "observations": observations[-30:],
            }
        time.sleep(1.0)
    return {
        "stopped": False,
        "seconds": round(time.monotonic() - started, 2),
        "observations": observations[-30:],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("node", choices=ALLOWED_NODES)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--wait", type=float, default=60.0)
    parser.add_argument("--out")
    args = parser.parse_args()
    started = now()
    evidence = {
        "started_at": started,
        "finished_at": None,
        "node": args.node,
        "interface": "VirtualBox host controlvm poweroff",
        "before": status(args.node),
        "poweroff": poweroff(args.node, timeout=args.timeout),
    }
    evidence["wait"] = wait_stopped(args.node, args.wait)
    evidence["fenced"] = bool(evidence["wait"].get("stopped"))
    evidence["finished_at"] = now()
    rendered = json.dumps(evidence, indent=2) + "\n"
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered)
    print(rendered)
    return 0 if evidence["fenced"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
