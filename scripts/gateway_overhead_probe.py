"""Measure idle gateway overhead separately from mock-provider time.

For each sequential request, compare client-observed wall time with the
winning provider attempt latency in the request ledger. The difference includes
loopback networking, gateway routing, admission, accounting and response
serialization; it is an upper bound, not a CPU profile. Run only when the
gateway is otherwise idle.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "evidence"
BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")
COUNT = int(os.environ.get("SHG_OVERHEAD_REQUESTS", "60"))
UNBUDGETED = os.environ.get("SHG_OVERHEAD_UNBUDGETED", "1") == "1"


def git_identity() -> str:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{commit}-dirty" if dirty else commit


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return round(float(ordered[index]), 2)


async def main() -> None:
    if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
        raise SystemExit(
            "SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY and SHG_DEMO_CHAOS_KEY are required"
        )
    admin = {"X-Admin-Key": ADMIN_KEY}
    chaos = {"X-Chaos-Key": CHAOS_KEY}
    auth = {"X-API-Key": API_KEY}
    tenant: dict[str, object] | None = None
    feature = f"overhead-{uuid4().hex[:8]}"
    async with httpx.AsyncClient(base_url=BASE, timeout=60.0) as client:
        if UNBUDGETED:
            created = await client.post(
                "/api/admin/tenants",
                headers=admin,
                json={
                    "name": f"bench-overhead-{uuid4().hex[:8]}",
                    "rate_limit_rpm": 100_000,
                    "daily_budget_usd": None,
                    "monthly_budget_usd": None,
                    "cache_enabled": False,
                },
            )
            created.raise_for_status()
            tenant = created.json()
            key_response = await client.post(
                f"/api/admin/tenants/{tenant['id']}/keys",
                headers=admin,
                json={"name": "overhead"},
            )
            key_response.raise_for_status()
            auth = {"X-API-Key": key_response.json()["api_key"]}
        for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
            await client.delete(f"/internal/chaos/{provider}", headers=chaos)
        for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
            await client.post(f"/api/admin/breakers/{provider}/reset", headers=admin)
        for index in range(5):
            await client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "smart-chat",
                    "messages": [{"role": "user", "content": f"warmup {index}"}],
                    "max_tokens": 10,
                    "feature": feature,
                },
            )
        rows = []
        for index in range(COUNT):
            started = perf_counter()
            response = await client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "smart-chat",
                    "messages": [
                        {
                            "role": "user",
                            "content": f"overhead probe {index} {uuid4().hex[:6]}",
                        }
                    ],
                    "max_tokens": 20,
                    "feature": feature,
                },
            )
            wall_ms = (perf_counter() - started) * 1000
            if response.status_code != 200:
                raise SystemExit(
                    f"request failed: {response.status_code} {response.text[:300]}"
                )
            request_id = response.headers["X-Request-Id"]
            phases: dict[str, float] = {}
            cpu_phases: dict[str, float] = {}
            timing_header = response.headers.get("Server-Timing", "")
            for item in timing_header.split(","):
                name, _, parameter = item.strip().partition(";dur=")
                if not name or not parameter:
                    continue
                wall_text, _, cpu_text = parameter.partition(";cpu=")
                try:
                    phases[name] = float(wall_text)
                    if cpu_text:
                        cpu_phases[name] = float(cpu_text)
                except ValueError:
                    continue
            detail = (
                await client.get(f"/api/admin/requests/{request_id}", headers=admin)
            ).json()
            attempts = detail["request"].get("attempt_ledger") or []
            winner = next(
                (item for item in attempts if item.get("outcome") == "success"), None
            )
            if winner is None or winner.get("latency_ms") is None:
                raise SystemExit(f"no winning attempt for {request_id}")
            upstream_ms = float(winner["latency_ms"])
            rows.append(
                {
                    "index": index,
                    "wall_ms": round(wall_ms, 2),
                    "upstream_ms": round(upstream_ms, 2),
                    "overhead_ms": round(wall_ms - upstream_ms, 2),
                    "provider": winner.get("provider"),
                    "phases_ms": phases,
                    "phases_cpu_ms": cpu_phases,
                }
            )
    values = [item["overhead_ms"] for item in rows]
    phase_names = sorted({name for row in rows for name in row["phases_ms"]})

    def summarize_phase(field: str) -> dict[str, dict[str, float]]:
        return {
            name: {
                "p50_ms": percentile(
                    [row[field][name] for row in rows if name in row[field]], 0.50
                ),
                "p95_ms": percentile(
                    [row[field][name] for row in rows if name in row[field]], 0.95
                ),
                "mean_ms": round(
                    statistics.fmean(
                        [row[field][name] for row in rows if name in row[field]]
                    ),
                    2,
                ),
            }
            for name in phase_names
        }

    phase_summary = summarize_phase("phases_ms")
    phase_cpu_summary = summarize_phase("phases_cpu_ms")
    summary = {
        "phase_wall_ms": phase_summary,
        "phase_cpu_ms": phase_cpu_summary,
        "requests": len(rows),
        "min_ms": round(min(values), 2),
        "mean_ms": round(statistics.fmean(values), 2),
        "p50_ms": percentile(values, 0.50),
        "p90_ms": percentile(values, 0.90),
        "p95_ms": percentile(values, 0.95),
        "p99_ms": percentile(values, 0.99),
        "max_ms": round(max(values), 2),
    }
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "git_commit": git_identity(),
        "gateway_version": (await httpx.AsyncClient(base_url=BASE).get("/healthz"))
        .json()
        .get("version"),
        "base_url": BASE,
        "method": "sequential requests; client wall time minus winning provider-attempt latency",
        "tenant_scope": "unbudgeted"
        if tenant is not None
        else "configured_demo_tenant",
        "tenant_name": tenant.get("name") if tenant is not None else None,
        "summary": summary,
        "under_10ms_p95": summary["p95_ms"] < 10.0,
        "caveat": "Includes loopback HTTP, gateway admission/accounting/persistence and JSON serialization; not a CPU profile.",
        "rows": rows,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"gateway-overhead-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in payload.items() if k != "rows"}, indent=2))
    print("evidence:", path)


if __name__ == "__main__":
    asyncio.run(main())
