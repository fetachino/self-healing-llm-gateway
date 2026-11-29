"""Verify two gateway processes share Redis/PostgreSQL state consistently.

Run against two independently started backend processes that point at the same
database and Redis. Set SHG_DEMO_API_KEY and SHG_DEMO_ADMIN_KEY, plus
SHG_WORKER_BASE_URLS=http://127.0.0.1:8000,http://127.0.0.1:8010.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "benchmarks"))
import loadtest  # noqa: E402

OUT = ROOT / "docs" / "evidence"


async def main() -> None:
    workers = loadtest.WORKERS
    if len(workers) < 2:
        raise SystemExit("SHG_WORKER_BASE_URLS must name two backend workers")
    if not loadtest.API_KEY or not loadtest.ADMIN_KEY:
        raise SystemExit("SHG_DEMO_API_KEY and SHG_DEMO_ADMIN_KEY are required")
    clients = [httpx.AsyncClient(base_url=base, timeout=90.0) for base in workers[:2]]
    try:
        health = []
        for client in clients:
            response = await client.get("/healthz")
            health.append({"status": response.status_code, "body": response.json()})
        result = await loadtest.multi_worker_scenario(clients[0], 80)
    finally:
        for client in clients:
            await client.aclose()
    passed = (
        result.get("success_rate") == 1.0
        and result.get("sample_count_delta", 999) <= 1
    )
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "gateway_version": health[0]["body"].get("version") if health else None,
        "workers": workers[:2],
        "health": health,
        "result": result,
        "passed": passed,
        "caveat": "Single-host processes sharing one PostgreSQL and Redis; not a multi-host or HA result.",
    }
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"multi-worker-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in payload.items() if k != "health"}, indent=2))
    print("evidence:", path)
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())