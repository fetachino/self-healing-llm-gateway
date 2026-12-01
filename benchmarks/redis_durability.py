"""Measure observed Redis key survival across a Sentinel promotion.

This deliberately kills the master immediately after a write burst. It measures
the AOF/replication window for this single-host simulation; it does not prove
zero data loss in production.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "shg-ha-replicated"
REDIS_CONTAINERS = {
    "10.250.250.10": "redis-master",
    "10.250.250.11": "redis-replica-1",
    "10.250.250.12": "redis-replica-2",
}


def docker(
    *args: str, timeout: float = 30.0, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=input_text,
    )


def container(name: str) -> str:
    return f"{PROJECT}-{name}-1"


def master() -> str | None:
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


def count_keys(target: str, pattern: str) -> int | None:
    proc = docker(
        "exec",
        target,
        "redis-cli",
        "EVAL",
        "return #redis.call('keys', KEYS[1])",
        "1",
        pattern,
    )
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--keys", type=int, default=1000)
    parser.add_argument("--promotion-timeout", type=float, default=45.0)
    args = parser.parse_args()

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    run = str(int(time.time() * 1000))
    pattern = f"ha-durability:{run}:*"
    master_before = master()
    if not master_before:
        raise SystemExit("could not determine Redis master")
    host, _ = master_before.split(":", 1)
    master_container = REDIS_CONTAINERS.get(host)
    if not master_container:
        raise SystemExit(f"could not map Redis master {master_before}")
    target = container(master_container)
    commands = "\n".join(f"SET {pattern[:-1]}{i} v{i}" for i in range(args.keys)) + "\n"
    write_started = time.monotonic()
    write = docker(
        "exec", "-i", target, "redis-cli", "--pipe", input_text=commands, timeout=20.0
    )
    write_elapsed_ms = round((time.monotonic() - write_started) * 1000, 2)
    precount_started = time.monotonic()
    persisted_before = count_keys(target, pattern)
    precount_elapsed_ms = round((time.monotonic() - precount_started) * 1000, 2)
    kill_started = time.monotonic()
    kill = docker("kill", target)
    kill_elapsed_ms = round((time.monotonic() - kill_started) * 1000, 2)

    promoted = None
    deadline = time.monotonic() + args.promotion_timeout
    while time.monotonic() < deadline:
        current = master()
        if current and current != master_before:
            promoted = current
            break
        time.sleep(0.5)

    new_host = (promoted or "").split(":", 1)[0]
    new_container = REDIS_CONTAINERS.get(new_host)
    present_after = (
        count_keys(container(new_container), pattern) if new_container else None
    )
    docker("start", target)
    restarted = master()

    result: dict[str, Any] = {
        "generated_at": now(),
        "topology_scope": "single-host multi-container simulation; not production multi-host HA",
        "run": run,
        "keys_written": args.keys,
        "master_before": master_before,
        "master_container": target,
        "master_after": promoted,
        "master_after_restart": restarted,
        "write_elapsed_ms": write_elapsed_ms,
        "precount_elapsed_ms": precount_elapsed_ms,
        "kill_elapsed_ms": kill_elapsed_ms,
        "delay_between_write_and_kill_ms": round(
            (kill_started - write_started) * 1000, 2
        ),
        "write_exit_code": write.returncode,
        "kill_exit_code": kill.returncode,
        "persisted_before_kill": persisted_before,
        "present_on_new_master": present_after,
        "observed_lost_keys": None
        if present_after is None
        else args.keys - present_after,
        "aof_appendfsync": "everysec",
        "sentinel_down_after_ms": 5000,
        "promotion_observed": promoted is not None,
        "checks": {
            "write_completed": write.returncode == 0,
            "pre_kill_count_matches": persisted_before == args.keys,
            "promotion_observed": promoted is not None,
            "no_observed_loss": present_after == args.keys,
        },
    }
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["checks"], indent=2))
    print(
        f"written={args.keys} persisted_before={persisted_before} present_after={present_after} lost={result['observed_lost_keys']}"
    )
    print(f"evidence: {output}")
    return 0 if all(result["checks"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
