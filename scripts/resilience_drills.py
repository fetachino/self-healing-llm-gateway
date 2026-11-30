"""Execute single-host resilience drills against the running reference stack.

Each drill records the real timestamped outcome. This is not an HA claim: the
processes share one workstation and one Docker daemon. The goal is to prove the
gateway degrades visibly and recovers without manual database repair.

Usage (from the repository root, with the Compose stack up):

    backend/.venv/Scripts/python.exe scripts/resilience_drills.py

Environment:
    SHG_BASE_URL, SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY,
    SHG_BACKEND_CONTAINER, SHG_REDIS_CONTAINER, SHG_POSTGRES_CONTAINER
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
BACKEND = os.environ.get("SHG_BACKEND_CONTAINER", "self-healing-llm-gateway-backend-1")
REDIS = os.environ.get("SHG_REDIS_CONTAINER", "self-healing-llm-gateway-redis-1")
POSTGRES = os.environ.get("SHG_POSTGRES_CONTAINER", "self-healing-llm-gateway-postgres-1")
OUT = ROOT / "docs" / "evidence"

AUTH = {"Authorization": f"Bearer {API_KEY}"}
ADMIN = {"X-Admin-Key": ADMIN_KEY}


def now() -> str:
    return datetime.now(UTC).isoformat()


def http(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    data = None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(BASE + path, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        body = error.read()
        try:
            decoded = json.loads(body) if body else None
        except json.JSONDecodeError:
            decoded = body.decode("utf-8", "replace")
        return error.code, decoded
    except Exception as error:  # connection refused, reset, timeout
        return 0, {"error": type(error).__name__, "message": str(error)}


def docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(
            "docker " + " ".join(args) + " failed: " + (result.stderr or result.stdout).strip()
        )
    return (result.stdout or "").strip()


def wait_ready(timeout: float = 120.0) -> tuple[float, int, Any]:
    started = time.perf_counter()
    deadline = started + timeout
    last_status = 0
    last_body: Any = None
    while time.perf_counter() < deadline:
        last_status, last_body = http("GET", "/readyz", timeout=5.0)
        if last_status == 200:
            return round(time.perf_counter() - started, 3), last_status, last_body
        time.sleep(0.5)
    return round(time.perf_counter() - started, 3), last_status, last_body


def completion(label: str) -> dict[str, Any]:
    status, body = http(
        "POST",
        "/v1/chat/completions",
        {
            "model": "smart-chat",
            "messages": [{"role": "user", "content": f"resilience drill {label} {time.time_ns()}"}],
            "temperature": 0,
            "max_tokens": 32,
            "feature": "resilience-drill",
        },
        AUTH,
    )
    ok = status == 200 and isinstance(body, dict) and bool(body.get("id"))
    return {
        "ok": ok,
        "status": status,
        "request_id": body.get("id") if isinstance(body, dict) else None,
        "provider": ((body.get("gateway") or {}).get("provider") if isinstance(body, dict) else None),
        "error": body.get("error") if isinstance(body, dict) and not ok else None,
    }


def batch(label: str, count: int = 5) -> dict[str, Any]:
    started = time.perf_counter()
    results = [completion(f"{label}-{index}") for index in range(count)]
    return {
        "count": count,
        "succeeded": sum(1 for item in results if item["ok"]),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "providers": sorted(
            {str(item["provider"]) for item in results if item.get("provider")}
        ),
        "sample": results[:2],
    }


def gate_ready() -> dict[str, Any]:
    status, body = http("GET", "/readyz", timeout=5.0)
    return {"status": status, "body": body}


def run_drill(name: str, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    started = time.perf_counter()
    print(f"drill: {name}", flush=True)
    try:
        detail = action()
        if isinstance(detail, dict) and detail.get("passed") is False:
            result = "fail"
            failure = "drill detail reported passed=false"
            print(f"  FAILED: {failure}", flush=True)
        else:
            result = "pass"
            failure = None
    except Exception as error:  # keep running the remaining drills
        detail = {}
        result = "fail"
        failure = f"{type(error).__name__}: {error}"
        print(f"  FAILED: {failure}", flush=True)
    record = {
        "name": name,
        "result": result,
        "failure": failure,
        "portable_claim": "single-host reference stack only; not an HA or multi-host result",
        "started_at": now(),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "detail": detail,
    }
    print(f"  {result} in {record['elapsed_seconds']}s", flush=True)
    return record


def worker_restart() -> dict[str, Any]:
    before = gate_ready()
    pre = batch("before-worker-restart", 3)
    restart_started = time.perf_counter()
    docker("restart", BACKEND)
    ready_seconds, ready_status, ready_body = wait_ready()
    post = batch("after-worker-restart", 3)
    return {
        "before_ready": before,
        "before_requests": pre,
        "restart_seconds": round(time.perf_counter() - restart_started, 3),
        "ready_after_seconds": ready_seconds,
        "ready_status": ready_status,
        "ready_body": ready_body,
        "after_requests": post,
        "passed": (
            before["status"] == 200
            and pre["succeeded"] == pre["count"]
            and ready_status == 200
            and post["succeeded"] == post["count"]
        ),
    }


def redis_interruption() -> dict[str, Any]:
    before = gate_ready()
    pre = batch("before-redis-stop", 2)
    try:
        docker("stop", REDIS)
        time.sleep(1.5)
        during = gate_ready()
        during_request = completion("redis-down")
    finally:
        docker("start", REDIS)
    ready_seconds, ready_status, ready_body = wait_ready()
    post = batch("after-redis-start", 3)
    return {
        "before_ready": before,
        "before_requests": pre,
        "during_ready": during,
        "during_request": during_request,
        "ready_after_seconds": ready_seconds,
        "ready_status": ready_status,
        "ready_body": ready_body,
        "after_requests": post,
        "passed": (
            before["status"] == 200
            and during["status"] == 503
            and ready_status == 200
            and post["succeeded"] == post["count"]
        ),
    }


def postgres_interruption() -> dict[str, Any]:
    before = gate_ready()
    pre = batch("before-postgres-stop", 2)
    try:
        docker("stop", POSTGRES)
        time.sleep(1.5)
        during = gate_ready()
        during_request = completion("postgres-down")
    finally:
        docker("start", POSTGRES)
    ready_seconds, ready_status, ready_body = wait_ready(timeout=150.0)
    post = batch("after-postgres-start", 3)
    return {
        "before_ready": before,
        "before_requests": pre,
        "during_ready": during,
        "during_request": during_request,
        "ready_after_seconds": ready_seconds,
        "ready_status": ready_status,
        "ready_body": ready_body,
        "after_requests": post,
        "passed": (
            before["status"] == 200
            and during["status"] == 503
            and ready_status == 200
            and post["succeeded"] == post["count"]
        ),
    }


def main() -> int:
    if not API_KEY or not ADMIN_KEY:
        raise SystemExit("SHG_DEMO_API_KEY and SHG_DEMO_ADMIN_KEY are required")
    ready_seconds, ready_status, ready_body = wait_ready(timeout=90.0)
    if ready_status != 200:
        raise SystemExit(
            "Gateway did not become ready before drills: "
            + json.dumps({"seconds": ready_seconds, "status": ready_status, "body": ready_body})
        )
    health_status, health_body = http("GET", "/healthz")
    if health_status != 200:
        raise SystemExit("Gateway /healthz did not return 200 before drills")
    gateway_version = (health_body or {}).get("version")
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_path = OUT / f"resilience-drills-{stamp}.json"
    report: dict[str, Any] = {
        "generated_at": now(),
        "gateway_version": gateway_version,
        "scope": "Single-host Docker Compose reference stack. Process/container restarts are destructive by design and are not an HA failover test.",
        "base_url": BASE,
        "drills": [],
    }
    report["drills"].append(run_drill("worker_restart", worker_restart))
    report["drills"].append(run_drill("redis_interruption", redis_interruption))
    report["drills"].append(run_drill("postgres_interruption", postgres_interruption))
    report["passed"] = all(item["result"] == "pass" for item in report["drills"])
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"evidence: {report_path}", flush=True)
    print(f"all drills passed: {report['passed']}", flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
