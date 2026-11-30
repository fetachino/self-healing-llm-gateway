"""End-to-end drill for the local HA reference stack.

Proves, against real containers rather than mocks:
  * TLS is required and terminates at the load balancer;
  * both gateways are healthy and receive round-robin traffic;
  * an active health check removes a stopped gateway and requests continue;
  * the recovered gateway is restored to rotation.

The stack is single-host and uses deterministic mock providers. Results are
saved under docs/evidence/ and must not be described as multi-host HA.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs" / "evidence"
COMPOSE = [
    "docker",
    "compose",
    "--env-file",
    ".env",
    "-f",
    "deploy/ha/docker-compose.yml",
]
PAYLOAD = {
    "model": "smart-chat",
    "messages": [{"role": "user", "content": "HA drill"}],
    "max_tokens": 8,
    "cache": False,
}


def _load_key() -> str:
    if os.environ.get("SHG_DEMO_API_KEY"):
        return os.environ["SHG_DEMO_API_KEY"]
    env_file = ROOT / ".env"
    values: dict[str, str] = {}
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip('"').strip("'")
    key = values.get("SHG_BOOTSTRAP_API_KEY") or values.get("SHG_DEMO_API_KEY")
    if not key:
        raise SystemExit("SHG_DEMO_API_KEY or SHG_BOOTSTRAP_API_KEY is required")
    return key


def _compose(*args: str) -> None:
    subprocess.run(
        [*COMPOSE, *args], cwd=ROOT, check=True, capture_output=True, text=True
    )


def _stats(client: httpx.Client) -> dict[str, dict[str, str]]:
    response = client.get("http://127.0.0.1:8404/stats;csv")
    response.raise_for_status()
    lines = response.text.splitlines()
    if lines:
        lines[0] = lines[0].lstrip("# ")
    rows = csv.DictReader(io.StringIO("\n".join(lines)))
    return {row["svname"]: row for row in rows if row.get("pxname") == "gateways"}


def _wait(
    predicate, timeout: float, interval: float = 1.0, label: str = "condition"
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for {label}; last={last!r}")


def _request(
    client: httpx.Client, headers: dict[str, str], node: str | None = None
) -> str:
    response = client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    response.raise_for_status()
    actual = response.headers.get("x-gateway-node")
    if node is not None and actual != node:
        raise AssertionError(f"expected {node}, got {actual!r}")
    return actual or ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="https://127.0.0.1:8443")
    parser.add_argument("--stats-url", default="http://127.0.0.1:8404/stats;csv")
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()

    headers = {
        "Authorization": f"Bearer {_load_key()}",
        "Content-Type": "application/json",
    }
    started_at = datetime.now(timezone.utc)
    evidence: dict[str, Any] = {
        "generated_at": started_at.isoformat(),
        "topology": "single-host local reference: two gateway containers behind HAProxy 2.9 with active /readyz checks and TLS",
        "base_url": args.base_url,
        "status": "FAILED",
        "steps": {},
    }

    gateway_stopped = False
    with httpx.Client(
        base_url=args.base_url, verify=False, timeout=args.timeout
    ) as client:
        try:
            health = client.get("/healthz")
            health.raise_for_status()
            evidence["steps"]["tls_health"] = {
                "passed": health.status_code == 200,
                "status_code": health.status_code,
                "tls": args.base_url.startswith("https://"),
            }

            plain_http_ok = False
            plain_http_status: int | None = None
            plain_http_error: str | None = None
            try:
                plain = httpx.get("http://127.0.0.1:8443/healthz", timeout=5.0)
                plain_http_status = plain.status_code
                plain_http_ok = plain.status_code == 200
            except httpx.HTTPError as exc:
                plain_http_error = type(exc).__name__
            evidence["steps"]["plaintext_rejected"] = {
                "passed": not plain_http_ok,
                "status_code": plain_http_status,
                "error": plain_http_error,
            }

            both_up = _wait(
                lambda: (
                    lambda s: s
                    if s.get("gateway-a", {}).get("status") == "UP"
                    and s.get("gateway-b", {}).get("status") == "UP"
                    else None
                )(_stats(client)),
                args.timeout,
                label="both gateways UP",
            )
            evidence["steps"]["both_gateways_up"] = {
                "passed": True,
                "servers": {
                    name: both_up[name]["status"] for name in ("gateway-a", "gateway-b")
                },
            }

            initial_counts = {
                name: int(both_up[name]["stot"]) for name in ("gateway-a", "gateway-b")
            }
            nodes = [_request(client, headers) for _ in range(12)]
            distribution = {
                name: nodes.count(name) for name in ("gateway-a", "gateway-b")
            }
            evidence["steps"]["round_robin"] = {
                "passed": all(count > 0 for count in distribution.values()),
                "requests": len(nodes),
                "nodes": distribution,
            }

            _compose("stop", "gateway-b")
            gateway_stopped = True
            down = _wait(
                lambda: (
                    lambda s: s
                    if s.get("gateway-b", {}).get("status") == "DOWN"
                    else None
                )(_stats(client)),
                args.timeout,
                label="gateway-b DOWN",
            )
            evidence["steps"]["health_removal"] = {
                "passed": True,
                "gateway_b_status": down["gateway-b"]["status"],
                "check_status": down["gateway-b"].get("check_status"),
            }

            failover_nodes = [
                _request(client, headers, node="gateway-a") for _ in range(10)
            ]
            evidence["steps"]["failover_requests"] = {
                "passed": all(node == "gateway-a" for node in failover_nodes),
                "requests": len(failover_nodes),
                "nodes": {
                    name: failover_nodes.count(name)
                    for name in ("gateway-a", "gateway-b")
                },
            }

            _compose("start", "gateway-b")
            gateway_stopped = False
            recovered = _wait(
                lambda: (
                    lambda s: s
                    if s.get("gateway-b", {}).get("status") == "UP"
                    else None
                )(_stats(client)),
                args.timeout,
                label="gateway-b UP",
            )
            recovery_nodes = [_request(client, headers) for _ in range(12)]
            recovery_distribution = {
                name: recovery_nodes.count(name) for name in ("gateway-a", "gateway-b")
            }
            evidence["steps"]["gateway_recovery"] = {
                "passed": all(count > 0 for count in recovery_distribution.values()),
                "requests": len(recovery_nodes),
                "nodes": recovery_distribution,
                "gateway_b_status": recovered["gateway-b"]["status"],
            }

            final_stats = _stats(client)
            evidence["haproxy"] = {
                name: {
                    "status": row["status"],
                    "check_status": row.get("check_status"),
                    "check_code": row.get("check_code"),
                    "total_requests": int(row["stot"]),
                    "http_5xx": int(row.get("hrsp_5xx") or 0),
                }
                for name, row in final_stats.items()
            }
            evidence["initial_server_requests"] = initial_counts
            evidence["status"] = (
                "PASS"
                if all(step.get("passed") for step in evidence["steps"].values())
                else "FAILED"
            )
        except Exception as exc:  # noqa: BLE001 - the drill records the failure
            evidence["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if gateway_stopped:
                try:
                    _compose("start", "gateway-b")
                except Exception as exc:  # noqa: BLE001
                    evidence["restore_error"] = str(exc)

    evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    path = EVIDENCE / f"ha-tls-drill-{stamp}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {"status": evidence["status"], "evidence": str(path.relative_to(ROOT))},
            indent=2,
        )
    )
    return 0 if evidence["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
