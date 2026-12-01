"""End-to-end smoke check against a disposable PostgreSQL + Redis stack.

Run with SHG_DATABASE_URL/SHG_REDIS_URL pointing at disposable services. It drops
every table first, so it refuses to run outside development/test.
"""

from __future__ import annotations

import json
import os
import sys
import time

os.environ.setdefault("SHG_ENVIRONMENT", "test")
os.environ.setdefault(
    "SHG_DATABASE_URL", "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
)
os.environ.setdefault("SHG_REDIS_URL", "redis://localhost:6379/9")
os.environ.setdefault("SHG_LOG_JSON", "false")
os.environ.setdefault("SHG_SEED_DEMO_DATA", "true")
os.environ.setdefault(
    "SHG_BOOTSTRAP_API_KEY", "shg_live_5eed0001_smoke-secret-do-not-use"
)
os.environ.setdefault("SHG_BOOTSTRAP_TENANT_NAME", "smoke")
os.environ.setdefault("SHG_CHAOS_ENABLED", "true")
os.environ.setdefault("SHG_CHAOS_API_KEY", "smoke-chaos-key")

from fastapi.testclient import TestClient  # noqa: E402

from app.bootstrap import bootstrap  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import create_all, dispose_engine, drop_all  # noqa: E402
from app.main import create_app  # noqa: E402
from app.redis_state import get_store  # noqa: E402

API_KEY = os.environ["SHG_BOOTSTRAP_API_KEY"]
ADMIN = {"X-Admin-Key": get_settings().admin_api_key.get_secret_value()}
AUTH = {"Authorization": f"Bearer {API_KEY}"}
CHAOS = {"X-Chaos-Key": "smoke-chaos-key"}
FAILURES: list[str] = []


def check(label: str, condition: bool, detail: object = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {label} {detail}")
    if not condition:
        FAILURES.append(label)


async def prepare() -> None:
    await drop_all()
    await create_all()
    await bootstrap()
    await get_store().client.flushdb()
    await get_store().close()
    await dispose_engine()


def main() -> int:
    settings = get_settings()
    if settings.environment == "production":
        print("refusing to run against production")
        return 2
    import asyncio

    asyncio.run(prepare())
    app = create_app()
    with TestClient(app) as client:
        r = client.get("/healthz")
        check("liveness", r.status_code == 200, r.text)
        r = client.get("/readyz")
        check("readiness", r.status_code == 200, r.text)
        r = client.post(
            "/v1/chat/completions",
            json={
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "hello gateway"}],
            },
        )
        check("auth required", r.status_code == 401, r.text)
        payload = {
            "model": "smart-chat",
            "messages": [
                {"role": "user", "content": "Explain circuit breakers briefly."}
            ],
            "temperature": 0,
            "max_tokens": 64,
        }
        r = client.post("/v1/chat/completions", json=payload, headers=AUTH)
        check("completion", r.status_code == 200, r.text[:300])
        body = r.json()
        provider = body.get("gateway", {}).get("provider")
        check("primary provider used", provider == "mock-primary", provider)
        check(
            "usage present",
            body.get("usage", {}).get("total_tokens", 0) > 0,
            body.get("usage"),
        )
        check(
            "cost labelled",
            body.get("gateway", {}).get("cost", {}).get("source")
            in ("gateway_estimate", "provider_reported"),
            body.get("gateway", {}).get("cost"),
        )

        r = client.post("/v1/chat/completions", json=payload, headers=AUTH)
        check(
            "cache hit",
            r.status_code == 200 and r.json()["gateway"]["cache_hit"] is True,
            r.text[:200],
        )

        r = client.get("/v1/models", headers=AUTH)
        models = [item["id"] for item in r.json().get("data", [])]
        check("model catalog", r.status_code == 200 and "smart-chat" in models, models)

        idem = {"Idempotency-Key": "smoke-idem-1"}
        first = client.post(
            "/v1/chat/completions", json=payload, headers={**AUTH, **idem}
        )
        second = client.post(
            "/v1/chat/completions", json=payload, headers={**AUTH, **idem}
        )
        check(
            "idempotent replay",
            first.status_code == 200
            and second.status_code == 200
            and second.headers.get("Idempotency-Replayed") == "true",
            second.headers.get("Idempotency-Replayed"),
        )

        r = client.post(
            "/internal/chaos",
            json={
                "provider": "mock-primary",
                "mode": "server_error",
                "rate": 1.0,
                "duration_seconds": 120,
            },
            headers=CHAOS,
        )
        check("chaos inject", r.status_code == 200, r.text[:300])
        r = client.post(
            "/internal/chaos",
            json={
                "provider": "mock-secondary",
                "mode": "timeout",
                "rate": 1.0,
                "duration_seconds": 120,
            },
            headers=CHAOS,
        )
        check("chaos inject second", r.status_code == 200, r.text[:300])
        failover_payload = {
            **payload,
            "messages": [{"role": "user", "content": "failover probe unique 1"}],
            "temperature": None,
        }
        r = client.post("/v1/chat/completions", json=failover_payload, headers=AUTH)
        failover_body = r.json()
        check("failover succeeded", r.status_code == 200, r.text[:300])
        check(
            "failed over to tertiary",
            failover_body.get("gateway", {}).get("provider") == "mock-tertiary",
            failover_body.get("gateway"),
        )
        check(
            "two failovers recorded",
            failover_body.get("gateway", {}).get("failovers") == 2,
            failover_body.get("gateway"),
        )
        check(
            "attempts bounded",
            failover_body.get("gateway", {}).get("attempts") == 3,
            failover_body.get("gateway"),
        )
        # Drive at least the configured minimum observation count through the
        # primary failure. Three requests are not enough when the deployment
        # uses the default ten-observation breaker.
        breaker_probes = max(2, settings.breaker_min_observations)
        for index in range(breaker_probes - 1):
            extra = {
                **failover_payload,
                "messages": [
                    {"role": "user", "content": f"breaker threshold probe {index}"}
                ],
            }
            extra_response = client.post(
                "/v1/chat/completions", json=extra, headers=AUTH
            )
            check(
                f"breaker probe request {index + 2} served",
                extra_response.status_code == 200,
                extra_response.text[:200],
            )

        metrics_headers = {}
        if settings.metrics_token:
            metrics_headers["Authorization"] = (
                f"Bearer {settings.metrics_token.get_secret_value()}"
            )
        r = client.get("/metrics", headers=metrics_headers)
        check(
            "prometheus metrics",
            "shg_failover_total" in r.text and "shg_circuit_breaker_state" in r.text,
            len(r.text),
        )

        r = client.get("/api/admin/overview?window_minutes=60", headers=ADMIN)
        overview = r.json()
        check(
            "admin overview",
            r.status_code == 200 and overview["totals"]["requests"] >= 4,
            json.dumps(overview.get("totals", {})),
        )
        check(
            "admin auth enforced", client.get("/api/admin/overview").status_code == 403
        )

        r = client.get("/api/admin/providers", headers=ADMIN)
        check(
            "provider health",
            r.status_code == 200 and len(r.json()["providers"]) >= 4,
            len(r.json().get("providers", [])),
        )

        r = client.get("/api/admin/breakers", headers=ADMIN)
        breaker_states = {
            item["provider"]: item["state"] for item in r.json()["breakers"].values()
        }
        check(
            "breaker opened",
            breaker_states.get("mock-primary") == "open",
            breaker_states,
        )

        r = client.post(
            "/v1/chat/completions",
            json={
                **failover_payload,
                "deferred": True,
                "messages": [{"role": "user", "content": "deferred job unique 1"}],
            },
            headers=AUTH,
        )
        check("deferred accepted", r.status_code == 202, r.text[:300])
        job_id = r.json()["id"]
        completed = None
        for _ in range(40):
            poll = client.get(f"/v1/deferred/{job_id}", headers=AUTH)
            if poll.status_code == 200:
                completed = poll.json()
                break
            time.sleep(0.25)
        check(
            "deferred completed",
            completed is not None and completed.get("object") == "chat.completion",
            str(completed)[:300],
        )

        stream_payload = {
            **payload,
            "stream": True,
            "messages": [{"role": "user", "content": "stream this unique"}],
        }
        with client.stream(
            "POST", "/v1/chat/completions", json=stream_payload, headers=AUTH
        ) as response:
            stream_text = "".join(response.iter_text())
        check(
            "streaming sse",
            response.status_code == 200
            and "chat.completion.chunk" in stream_text
            and "[DONE]" in stream_text,
            stream_text[:200],
        )

        r = client.get("/api/admin/config", headers=ADMIN)
        check(
            "config endpoint",
            r.status_code == 200
            and r.json()["app"]["default_public_model"] == "smart-chat",
            r.text[:200],
        )

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} checks -> {FAILURES}")
        return 1
    print("ALL SMOKE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
