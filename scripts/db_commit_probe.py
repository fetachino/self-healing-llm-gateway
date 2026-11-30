"""Measure the durable PostgreSQL insert+commit floor outside the gateway.

This is a diagnostic, not an acceptance benchmark. It uses the same database
and default synchronous_commit setting as the gateway, writes one row per
transaction to a temporary ordinary table, and reports the wall time of the
INSERT round trip and the COMMIT round trip separately. The table is dropped
in a finally block. Credentials are never printed.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.environ.get("SHG_DB_COMMIT_OUT", str(ROOT / "docs" / "evidence")))
SAMPLES = int(os.environ.get("SHG_DB_COMMIT_SAMPLES", "60"))


def _dsn() -> str:
    raw = os.environ.get("SHG_DATABASE_URL", "")
    if raw.startswith("postgresql+asyncpg://"):
        return "postgresql://" + raw.split("://", 1)[1]
    if raw.startswith(("postgresql://", "postgres://")):
        return raw
    raise SystemExit("SHG_DATABASE_URL must point at PostgreSQL for this probe")


def _percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(
            ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))], 3
        )

    return {
        "min_ms": round(ordered[0], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
        "p50_ms": at(0.50),
        "p95_ms": at(0.95),
        "p99_ms": at(0.99),
        "max_ms": round(ordered[-1], 3),
    }


async def _run() -> None:
    table = "shg_commit_probe_" + uuid.uuid4().hex[:12]
    conn = await asyncpg.connect(_dsn())
    inserts: list[float] = []
    commits: list[float] = []
    pings: list[float] = []
    try:
        await conn.execute(
            f"CREATE TABLE {table} (id bigserial PRIMARY KEY, payload text NOT NULL)"
        )
        for i in range(5):
            await conn.execute(
                f"INSERT INTO {table} (payload) VALUES ($1)", f"warmup-{i}"
            )
        for i in range(SAMPLES):
            async with conn.transaction():
                t0 = time.perf_counter()
                await conn.execute(
                    f"INSERT INTO {table} (payload) VALUES ($1)", f"probe-{i}"
                )
                inserts.append((time.perf_counter() - t0) * 1000)
                t1 = time.perf_counter()
            commits.append((time.perf_counter() - t1) * 1000)
            t2 = time.perf_counter()
            await conn.fetchval("SELECT 1")
            pings.append((time.perf_counter() - t2) * 1000)
    finally:
        try:
            await conn.execute(f"DROP TABLE IF EXISTS {table}")
        finally:
            await conn.close()
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        commit_sha = commit.stdout.strip() or None
    except OSError:
        commit_sha = None
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "git_commit": commit_sha,
        "method": "asyncpg autocommit off; one INSERT then COMMIT per durable ordinary table",
        "database": "PostgreSQL container/local DSN from SHG_DATABASE_URL",
        "samples": SAMPLES,
        "insert_round_trip": _percentiles(inserts),
        "commit_round_trip": _percentiles(commits),
        "select_1_round_trip": _percentiles(pings),
        "caveat": "Commit floor excludes gateway auth, budget, serialization and HTTP; it is the durability cost the gateway cannot remove without changing synchronous_commit.",
    }
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"db-commit-floor-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))
    print("evidence:", path)


if __name__ == "__main__":
    asyncio.run(_run())
