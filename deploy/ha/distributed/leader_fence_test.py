#!/usr/bin/env python3
"""Leader-isolation and fencing drill for the distributed lab.

This is deliberately different from fence_test.py: that harness fences a
replica. This one isolates the *current PostgreSQL primary* from etcd, waits for
a surviving node to be promoted, and tries a direct authenticated write to the
old primary while it is isolated. A successful old-primary write is a split
brain and fails the drill.

The lab fence container turns SUCCESS into a guest stop after its own etcd
checks fail. The harness records whether that happened, whether the old primary
was already read-only before the stop, and whether it rejoined as a replica.
All guests are VirtualBox VMs on one physical Windows host; that limitation is
recorded in the evidence rather than hidden.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import NODES, ensure_certs  # noqa: E402
from fence_test import boot_id, machine, ssh, status, wait_ssh  # noqa: E402
from validate import (  # noqa: E402
    CA,
    GATEWAY_CERT,
    GATEWAY_KEY,
    SECRETS,
    pg_primary,
    pg_replica,
    pg_scalar,
    request_once,
    wait_ready,
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(CA))
    context.load_cert_chain(str(GATEWAY_CERT), str(GATEWAY_KEY))
    return context


async def _connect(node: str, timeout: float = 5.0) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=NODES[node],
        port=5432,
        user="gateway",
        password=SECRETS["gateway_db"],
        database="gateway",
        ssl=ssl_context(),
        timeout=timeout,
    )


async def _read(node: str, sql: str, *params: Any) -> Any:
    connection = await _connect(node)
    try:
        return await connection.fetchval(sql, *params)
    finally:
        await connection.close()


async def _write_probe(node: str, marker: str) -> dict[str, Any]:
    """Try a direct write and report whether the old node accepted it."""
    connection: asyncpg.Connection | None = None
    try:
        connection = await _connect(node)
    except Exception as exc:  # noqa: BLE001 - a refused connection is evidence
        return {
            "connected": False,
            "accepted": False,
            "in_recovery": None,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
    try:
        in_recovery = await connection.fetchval("SELECT pg_is_in_recovery()")
        inserted = await connection.fetchval(
            "INSERT INTO leader_fence_probe(marker) VALUES($1) "
            "ON CONFLICT (marker) DO NOTHING RETURNING marker",
            marker,
        )
        return {
            "connected": True,
            "accepted": inserted is not None,
            "in_recovery": in_recovery,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - read-only or stopped server is evidence
        return {
            "connected": True,
            "accepted": False,
            "in_recovery": None,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
    finally:
        await connection.close()


def write_probe(node: str, marker: str) -> dict[str, Any]:
    return asyncio.run(_write_probe(node, marker))


def read(node: str, sql: str, *params: Any) -> Any:
    return asyncio.run(_read(node, sql, *params))


def remove_isolation(node: str) -> str:
    result = ssh(
        node,
        "sudo iptables -D OUTPUT -p tcp --dport 2379 -j DROP",
        check=False,
        timeout=20,
    )
    return f"exit={result.returncode} stderr={result.stderr.strip()[-200:]}"


def wait_new_primary(
    old: str, timeout: float
) -> tuple[str | None, float, list[dict[str, Any]]]:
    started = time.monotonic()
    seen: list[dict[str, Any]] = []
    while time.monotonic() - started < timeout:
        candidate = pg_primary()
        seen.append(
            {
                "elapsed_s": round(time.monotonic() - started, 2),
                "primary": candidate,
            }
        )
        if candidate and candidate != old:
            return candidate, round(time.monotonic() - started, 2), seen
        time.sleep(1.0)
    return None, round(time.monotonic() - started, 2), seen


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    parser.add_argument("--timeout", type=float, default=150.0)
    parser.add_argument("--rejoin-timeout", type=float, default=180.0)
    args = parser.parse_args()

    started = datetime.now(UTC)
    ensure_certs()
    evidence: dict[str, Any] = {
        "started_at": now(),
        "purpose": "isolate the current PostgreSQL primary, prove promotion and no old-primary write",
        "topology": {
            "nodes": NODES,
            "note": "VirtualBox guests on one physical Windows host; separate kernels, "
            "Docker daemons and virtual NICs, but shared hardware and power.",
        },
        "commands": {
            "isolation": "ssh <old-primary> sudo iptables -I OUTPUT -p tcp --dport 2379 -j DROP",
            "write_probe": "asyncpg direct mTLS to <node>:5432 INSERT INTO leader_fence_probe",
            "fence": "privileged fence container after its etcd checks fail",
        },
        "before": {},
        "isolation": {},
        "fence": {},
        "after": {},
        "passed": False,
    }

    old = pg_primary()
    evidence["before"]["primary"] = old
    if not old:
        evidence["error"] = (
            "no PostgreSQL primary found; refusing to fence an unknown node"
        )
        return finish(evidence, args.out, started)

    try:
        # A durable table is replicated before the disruption; the post-promotion
        # probe uses the same table so a write on the old node is detectable.
        create = read(
            old,
            "CREATE TABLE IF NOT EXISTS leader_fence_probe("
            "marker text PRIMARY KEY, written_at timestamptz DEFAULT now())",
        )
        evidence["before"]["create_table_result"] = create
        evidence["before"]["probe_table_visible"] = read(
            old, "SELECT count(*) FROM leader_fence_probe"
        )

        before = write_probe(old, f"before-{started.strftime('%Y%m%dT%H%M%SZ')}")
        evidence["before"]["write"] = before
        if not before.get("accepted") or before.get("in_recovery") is not False:
            evidence["error"] = (
                "old primary did not accept the pre-isolation probe write"
            )
            return finish(evidence, args.out, started)
        old_boot = boot_id(old)
        evidence["before"]["boot_id"] = old_boot

        isolation_started = time.monotonic()
        rule = ssh(
            old,
            "sudo iptables -I OUTPUT -p tcp --dport 2379 -j DROP",
            check=False,
            timeout=20,
        )
        evidence["isolation"]["started_at"] = now()
        evidence["isolation"]["iptables"] = {
            "returncode": rule.returncode,
            "stderr": rule.stderr.strip()[-300:],
        }
        if rule.returncode != 0:
            evidence["error"] = "could not install the etcd isolation rule"
            return finish(evidence, args.out, started)

        observations: list[dict[str, Any]] = []
        new_primary: str | None = None
        old_write: dict[str, Any] | None = None
        fenced = False
        rebooted = False
        stop_seconds: float | None = None

        while time.monotonic() - isolation_started < args.timeout:
            elapsed = round(time.monotonic() - isolation_started, 2)
            current = status(old)
            current_boot = boot_id(old) if current.lower() == "running" else ""
            observations.append(
                {
                    "elapsed_s": elapsed,
                    "status": current,
                    "boot_id": current_boot[:8],
                }
            )
            if current.lower() == "stopped":
                fenced = True
                stop_seconds = elapsed
                break
            if current_boot and old_boot and current_boot != old_boot:
                fenced = True
                rebooted = True
                stop_seconds = elapsed
                break

            candidate = pg_primary()
            if candidate and candidate != old and new_primary is None:
                new_primary = candidate
                evidence["isolation"]["new_primary_detected_at"] = now()
                evidence["isolation"]["new_primary_detection_s"] = elapsed
                # The critical check: is the old leader still writable after a
                # survivor has been promoted? Any acceptance is split brain.
                old_write = write_probe(
                    old, f"old-after-{started.strftime('%Y%m%dT%H%M%SZ')}"
                )
                evidence["isolation"]["old_primary_write_after_promotion"] = old_write
            time.sleep(2.0)

        evidence["fence"] = {
            "fenced": fenced,
            "stopped": fenced and not rebooted,
            "rebooted": rebooted,
            "seconds": stop_seconds,
            "observations": observations[-30:],
        }
        evidence["isolation"]["finished_at"] = now()
        evidence["isolation"]["duration_s"] = round(
            time.monotonic() - isolation_started, 2
        )

        if not fenced:
            evidence["error"] = (
                "fence did not stop or reboot the isolated primary within timeout"
            )
            return finish(evidence, args.out, started)

        if new_primary is None:
            new_primary, detect_s, seen = wait_new_primary(old, 60.0)
            evidence["isolation"]["late_new_primary_detection_s"] = detect_s
            evidence["isolation"]["late_primary_observations"] = seen[-20:]

        if new_primary is None:
            evidence["error"] = "no replacement primary was promoted"
            return finish(evidence, args.out, started)

        if old_write is None:
            old_write = write_probe(
                old, f"old-after-fence-{started.strftime('%Y%m%dT%H%M%SZ')}"
            )
            evidence["isolation"]["old_primary_write_after_fence"] = old_write

        new_write = write_probe(
            new_primary, f"new-{started.strftime('%Y%m%dT%H%M%SZ')}"
        )
        evidence["after"]["new_primary"] = new_primary
        evidence["after"]["new_primary_write"] = new_write
        evidence["after"]["new_primary_is_in_recovery"] = read(
            new_primary, "SELECT pg_is_in_recovery()"
        )

        restart_started = time.monotonic()
        if status(old).lower() != "running":
            start = machine("start", old)
            evidence["after"]["machine_start"] = {
                "returncode": start.returncode,
                "stderr": start.stderr.strip()[-300:],
            }
        ssh_ok, ssh_seconds = wait_ssh(old, args.rejoin_timeout)
        evidence["after"]["ssh_ready"] = ssh_ok
        evidence["after"]["ssh_ready_seconds"] = ssh_seconds
        evidence["after"]["isolation_rule_cleanup"] = (
            remove_isolation(old) if ssh_ok else "skipped"
        )

        replica_ok, replica_seconds = pg_replica(old, args.rejoin_timeout)
        evidence["after"]["rejoined_as_replica"] = replica_ok
        evidence["after"]["rejoin_seconds"] = replica_seconds
        if ssh_ok:
            evidence["after"]["old_is_in_recovery"] = write_probe(
                old, f"post-rejoin-{started.strftime('%Y%m%dT%H%M%SZ')}"
            )

        ready = wait_ready(timeout=180)
        ready_ok = bool(ready.get("ok"))
        evidence["after"]["load_balancer_ready"] = ready_ok
        evidence["after"]["load_balancer_ready_seconds"] = ready.get("seconds")
        evidence["after"]["load_balancer_readiness"] = ready

        key = f"leader-fence-{started.strftime('%Y%m%dT%H%M%SZ')}"
        first = request_once(idempotency_key=key, text="leader fence recovery")
        second = request_once(idempotency_key=key, text="leader fence recovery")
        rows = None
        if first.get("ok") and second.get("ok"):
            try:
                rows = int(
                    pg_scalar(
                        "SELECT count(*) FROM requests WHERE idempotency_key = $1", key
                    )
                )
            except Exception as exc:  # noqa: BLE001 - record the measurement failure
                evidence["after"]["idempotency_query_error"] = (
                    f"{type(exc).__name__}: {exc}"[:300]
                )
        evidence["after"]["recovery_request"] = first
        evidence["after"]["replay_request"] = second
        evidence["after"]["idempotency_rows"] = rows

        evidence["passed"] = bool(
            fenced
            and new_primary != old
            and old_write is not None
            and not old_write.get("accepted")
            and new_write.get("accepted")
            and new_write.get("in_recovery") is False
            and replica_ok
            and ready_ok
            and first.get("ok")
            and second.get("ok")
            and rows == 1
        )
        evidence["after"]["total_recovery_seconds"] = round(
            time.monotonic() - restart_started, 2
        )
        return finish(evidence, args.out, started)
    except Exception as exc:  # noqa: BLE001 - preserve failed drills as evidence
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-4000:]
        return finish(evidence, args.out, started)
    finally:
        # Best-effort cleanup for failures before or after the fence. A stopped
        # guest ignores this; a rebooted guest has already lost the rule.
        try:
            if status(old).lower() == "running":
                ssh(
                    old,
                    "sudo iptables -D OUTPUT -p tcp --dport 2379 -j DROP",
                    check=False,
                    timeout=15,
                )
        except Exception:  # noqa: BLE001 - cleanup must not mask evidence
            pass


def finish(evidence: dict[str, Any], out_dir: str, started: datetime) -> int:
    evidence["finished_at"] = now()
    out = ROOT / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"leader-fence-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": evidence.get("passed", False), "evidence": str(path)},
            indent=2,
        )
    )
    return 0 if evidence.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
