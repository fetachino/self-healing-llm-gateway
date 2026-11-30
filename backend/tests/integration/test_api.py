from __future__ import annotations

import asyncio
import uuid

import pytest
from app import security
from app.config import get_settings
from app.db import get_session_factory
from app.models import Provider
from pydantic import SecretStr
from sqlalchemy import select

from tests.conftest import ADMIN_HEADERS, API_KEY, AUTH_HEADERS, CHAOS_HEADERS

PAYLOAD = {
    "model": "smart-chat",
    "messages": [{"role": "user", "content": "Explain why bounded retries matter."}],
    "temperature": 0,
    "max_tokens": 64,
}


async def test_authentication_is_required(client) -> None:
    response = await client.post("/v1/chat/completions", json=PAYLOAD)
    assert response.status_code == 401
    assert response.json()["error"]["class"] == "auth"
    assert response.headers["X-Request-Id"]


async def test_configured_node_name_is_returned(client, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "node_name", "gateway-a")
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.headers["X-Gateway-Node"] == "gateway-a"


async def test_auth_throttles_last_used_writes(client, monkeypatch) -> None:
    security._LAST_USED_WRITE.clear()
    tenants = (await client.get("/api/admin/tenants", headers=ADMIN_HEADERS)).json()["tenants"]
    prefix = API_KEY.split("_")[2]
    demo = None
    for candidate in tenants:
        listed = (
            await client.get(f"/api/admin/tenants/{candidate['id']}/keys", headers=ADMIN_HEADERS)
        ).json()["keys"]
        if any(item["key_prefix"] == prefix for item in listed):
            demo = candidate
            break
    assert demo is not None, "bootstrap API key must belong to a listed tenant"

    async def last_used() -> str | None:
        keys = (await client.get(f"/api/admin/tenants/{demo['id']}/keys", headers=ADMIN_HEADERS)).json()
        return next(item["last_used_at"] for item in keys["keys"] if item["key_prefix"] == prefix)

    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert first.status_code == 200
    first_used = await last_used()
    assert first_used is not None

    second = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert second.status_code == 200
    assert await last_used() == first_used

    monkeypatch.setattr(security, "_LAST_USED_INTERVAL_S", 0.0)
    await asyncio.sleep(0.01)
    third = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert third.status_code == 200
    assert await last_used() != first_used


async def test_readiness_fails_for_enabled_provider_without_credentials(client, monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    async with get_session_factory()() as session:
        row = (await session.execute(select(Provider).where(Provider.name == "litellm-openai"))).scalar_one()
        row.enabled = True
        await session.commit()
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["providers"] is False


async def test_client_request_id_must_be_bounded(client) -> None:
    supplied = "x" * 5000
    response = await client.get("/healthz", headers={"X-Request-Id": supplied})
    assert response.status_code == 200
    assert response.headers["X-Request-Id"] != supplied
    assert len(response.headers["X-Request-Id"]) == 36


async def test_client_request_id_is_echoed_when_valid(client) -> None:
    response = await client.get("/healthz", headers={"X-Request-Id": "client-id_123:ok"})
    assert response.status_code == 200
    assert response.headers["X-Request-Id"] == "client-id_123:ok"


async def test_server_timing_is_opt_in_and_reports_phases(client) -> None:
    settings = get_settings()
    was_enabled = settings.request_timing_enabled
    settings.request_timing_enabled = False
    try:
        normal = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
        assert normal.status_code == 200
        assert "Server-Timing" not in normal.headers

        settings.request_timing_enabled = True
        timed = await client.post(
            "/v1/chat/completions", json={**PAYLOAD, "cache": False}, headers=AUTH_HEADERS
        )
    finally:
        settings.request_timing_enabled = was_enabled

    assert timed.status_code == 200
    timing = timed.headers["Server-Timing"]
    for phase in ("auth", "config", "budget", "provider", "persist", "total"):
        assert f"{phase};dur=" in timing


async def test_completion_reports_routing_and_cost(client) -> None:
    response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["gateway"]["provider"] == "mock-primary"
    assert body["gateway"]["attempts"] == 1
    assert body["gateway"]["cost"]["source"] in ("gateway_estimate", "provider_reported")
    assert body["usage"]["total_tokens"] > 0
    assert response.headers["X-Gateway-Provider"] == "mock-primary"


async def test_cache_hit_after_deterministic_request(client) -> None:
    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    second = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert first.headers["X-Gateway-Cache"] == "miss"
    assert second.headers["X-Gateway-Cache"] == "hit"
    assert second.json()["gateway"]["cache_hit"] is True


async def test_admin_cost_does_not_double_count_cache_hits(client) -> None:
    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    second = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert first.status_code == second.status_code == 200
    first_cost = first.json()["gateway"]["cost"]["usd"]
    second_cost = second.json()["gateway"]["cost"]["usd"]
    assert first_cost > 0
    overview = (await client.get("/api/admin/overview", headers=ADMIN_HEADERS)).json()
    assert overview["totals"]["billable_requests"] == 1
    assert overview["totals"]["estimated_cost_usd"] == pytest.approx(first_cost, abs=1e-6)
    assert overview["totals"]["estimated_savings_usd"] == pytest.approx(second_cost, abs=1e-6)
    costs = (await client.get("/api/admin/costs", headers=ADMIN_HEADERS)).json()
    assert costs["totals"]["billable_requests"] == 1
    assert costs["totals"]["estimated_cost_usd"] == pytest.approx(first_cost, abs=1e-6)
    assert costs["totals"]["cache_savings_usd"] == pytest.approx(second_cost, abs=1e-6)


async def test_idempotent_replay(client) -> None:
    headers = {**AUTH_HEADERS, "Idempotency-Key": "test-idempotency-1"}
    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    second = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert second.headers["Idempotency-Replayed"] == "true"


async def test_idempotency_reused_with_different_payload_rejected(client) -> None:
    headers = {**AUTH_HEADERS, "Idempotency-Key": "reused-idempotency-key"}
    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    assert first.status_code == 200, first.text
    changed = {
        **PAYLOAD,
        "messages": [{"role": "user", "content": "A different prompt for the same idempotency key."}],
    }
    conflict = await client.post("/v1/chat/completions", json=changed, headers=headers)
    assert conflict.status_code == 422, conflict.text
    assert conflict.json()["error"]["code"] == "idempotency_key_reused"
    assert "Idempotency-Replayed" not in conflict.headers


async def test_idempotency_header_and_body_key_share_fingerprint(client) -> None:
    first = await client.post(
        "/v1/chat/completions",
        json=PAYLOAD,
        headers={**AUTH_HEADERS, "Idempotency-Key": "mixed-key"},
    )
    second = await client.post(
        "/v1/chat/completions",
        json={**PAYLOAD, "idempotency_key": "mixed-key"},
        headers=AUTH_HEADERS,
    )
    assert first.status_code == 200
    assert second.status_code == 200, second.text
    assert second.headers["Idempotency-Replayed"] == "true"
    assert second.json()["id"] == first.json()["id"]


async def test_streaming_rejects_idempotency_key(client) -> None:
    response = await client.post(
        "/v1/chat/completions",
        json={**PAYLOAD, "stream": True},
        headers={**AUTH_HEADERS, "Idempotency-Key": "stream-key"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_concurrent_idempotency_reservation_returns_conflict_then_replay(client) -> None:
    chaos = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "slow", "latency_ms": 250, "rate": 1.0},
        headers=CHAOS_HEADERS,
    )
    assert chaos.status_code == 200, chaos.text
    headers = {**AUTH_HEADERS, "Idempotency-Key": "concurrent-idempotency-1"}
    first, second = await asyncio.gather(
        client.post("/v1/chat/completions", json=PAYLOAD, headers=headers),
        client.post("/v1/chat/completions", json=PAYLOAD, headers=headers),
    )
    assert {first.status_code, second.status_code} == {200, 409}
    conflict = first if first.status_code == 409 else second
    assert conflict.json()["error"]["code"] == "idempotency_in_progress"
    replay = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    assert replay.status_code == 200
    assert replay.headers["Idempotency-Replayed"] == "true"


async def test_chunked_body_over_limit_is_rejected(client) -> None:
    async def oversized():
        yield b"{" + b" " * (256 * 1024 + 1)

    response = await client.post(
        "/v1/chat/completions",
        content=oversized(),
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


async def test_chunked_body_within_limit_is_replayed_to_app(client) -> None:
    import json

    body = json.dumps(PAYLOAD).encode()

    async def chunks():
        yield body[:10]
        yield body[10:]

    response = await client.post(
        "/v1/chat/completions",
        content=chunks(),
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text


async def test_validation_error_envelope(client) -> None:
    response = await client.post(
        "/v1/chat/completions", json={"model": "smart-chat", "messages": []}, headers=AUTH_HEADERS
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


async def test_unknown_model_returns_no_route(client) -> None:
    response = await client.post(
        "/v1/chat/completions", json={**PAYLOAD, "model": "does-not-exist"}, headers=AUTH_HEADERS
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_models_endpoint(client) -> None:
    response = await client.get("/v1/models", headers=AUTH_HEADERS)
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert {"smart-chat", "fast-chat"} <= ids


async def test_streaming_sse(client) -> None:
    stream_payload = {**PAYLOAD, "stream": True}
    chunks = []
    async with client.stream(
        "POST", "/v1/chat/completions", json=stream_payload, headers=AUTH_HEADERS
    ) as response:
        assert response.status_code == 200
        async for chunk in response.aiter_text():
            chunks.append(chunk)
    text = "".join(chunks)
    assert "chat.completion.chunk" in text
    assert "[DONE]" in text


async def test_streaming_capability_error_is_not_an_sse_200(client) -> None:
    response = await client.post(
        "/v1/chat/completions",
        json={
            **PAYLOAD,
            "model": "fast-chat",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Look up a value",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        },
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "provider_capability_mismatch"


async def test_streaming_fails_over_before_first_token(client) -> None:
    chaos = await client.post(
        "/internal/chaos",
        json={
            "provider": "mock-primary",
            "mode": "server_error",
            "rate": 1.0,
            "duration_seconds": 2,
        },
        headers=CHAOS_HEADERS,
    )
    assert chaos.status_code == 200, chaos.text
    stream_payload = {
        **PAYLOAD,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    chunks: list[str] = []
    async with client.stream(
        "POST", "/v1/chat/completions", json=stream_payload, headers=AUTH_HEADERS
    ) as response:
        assert response.status_code == 200
        async for chunk in response.aiter_text():
            chunks.append(chunk)
    text = "".join(chunks)
    assert "mock-secondary" in text
    assert "error" not in text.lower()
    assert "[DONE]" in text


async def test_streaming_tool_calls_are_forwarded(client) -> None:
    payload = {
        **PAYLOAD,
        "stream": True,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Look up a value",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    }
    chunks: list[str] = []
    async with client.stream("POST", "/v1/chat/completions", json=payload, headers=AUTH_HEADERS) as response:
        assert response.status_code == 200
        async for chunk in response.aiter_text():
            chunks.append(chunk)
    text = "".join(chunks)
    assert '"tool_calls"' in text
    assert '"name": "lookup"' in text
    assert '"finish_reason": "tool_calls"' in text
    assert "[DONE]" in text


async def test_tool_request_rejects_model_without_tool_support(client) -> None:
    response = await client.post(
        "/v1/chat/completions",
        json={
            **PAYLOAD,
            "model": "fast-chat",
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Look up a value",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        },
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "provider_capability_mismatch"


async def test_failover_does_not_use_provider_without_tool_support(client) -> None:
    for provider in ("mock-primary", "mock-secondary"):
        response = await client.post(
            "/internal/chaos",
            json={"provider": provider, "mode": "server_error", "rate": 1.0, "duration_seconds": 60},
            headers=CHAOS_HEADERS,
        )
        assert response.status_code == 200, response.text
    response = await client.post(
        "/v1/chat/completions",
        json={
            **PAYLOAD,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Look up a value",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        },
        headers=AUTH_HEADERS,
    )
    assert response.status_code in (500, 503), response.text
    attempts = response.json()["error"]["details"]["attempts"]
    assert attempts
    assert {attempt["provider"] for attempt in attempts} <= {"mock-primary", "mock-secondary"}


async def test_failover_to_next_priority_band(client) -> None:
    for provider in ("mock-primary", "mock-secondary"):
        response = await client.post(
            "/internal/chaos",
            json={"provider": provider, "mode": "server_error", "rate": 1.0, "duration_seconds": 60},
            headers=CHAOS_HEADERS,
        )
        assert response.status_code == 200, response.text
    response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    gateway = response.json()["gateway"]
    assert gateway["provider"] == "mock-tertiary"
    assert gateway["attempts"] == 3
    assert gateway["failovers"] == 2


async def test_deferred_queue_round_trip(client) -> None:
    response = await client.post(
        "/v1/chat/completions", json={**PAYLOAD, "deferred": True}, headers=AUTH_HEADERS
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]
    for _ in range(80):
        poll = await client.get(f"/v1/deferred/{job_id}", headers=AUTH_HEADERS)
        if poll.status_code == 200:
            body = poll.json()
            assert body["object"] == "chat.completion"
            request_id = body["gateway"]["request_id"]
            record = await client.get(f"/v1/requests/{request_id}", headers=AUTH_HEADERS)
            assert record.status_code == 200
            assert record.json()["deferred"] is True
            return
        await asyncio.sleep(0.1)
    pytest.fail("deferred job did not complete")


async def test_admin_endpoints_and_metric_exposure(client) -> None:
    await client.post("/v1/chat/completions", json=PAYLOAD, headers=AUTH_HEADERS)
    overview = await client.get("/api/admin/overview", headers=ADMIN_HEADERS)
    assert overview.status_code == 200
    assert overview.json()["totals"]["requests"] >= 1
    assert (await client.get("/api/admin/overview")).status_code == 403
    providers = await client.get("/api/admin/providers", headers=ADMIN_HEADERS)
    assert providers.status_code == 200
    assert {item["name"] for item in providers.json()["providers"]} >= {
        "mock-primary",
        "mock-secondary",
        "mock-tertiary",
    }
    token = get_settings().metrics_token
    metrics = await client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {token.get_secret_value()}"} if token else {},
    )
    assert "shg_requests_total" in metrics.text
    assert "shg_circuit_breaker_state" in metrics.text
    assert "authorization" not in metrics.text.lower()


async def test_metrics_token_can_protect_the_endpoint(client) -> None:
    settings = get_settings()
    previous = settings.metrics_token
    settings.metrics_token = SecretStr("metrics-secret")
    try:
        assert (await client.get("/metrics")).status_code == 401
        assert (await client.get("/metrics", headers={"X-Metrics-Token": "wrong"})).status_code == 401
        allowed = await client.get("/metrics", headers={"Authorization": "Bearer metrics-secret"})
        assert allowed.status_code == 200
        assert "shg_requests_total" in allowed.text
        lower = await client.get("/metrics", headers={"Authorization": "bearer metrics-secret"})
        assert lower.status_code == 200
        alternative = await client.get("/metrics", headers={"X-Metrics-Token": "metrics-secret"})
        assert alternative.status_code == 200
        both = await client.get(
            "/metrics",
            headers={"X-Metrics-Token": "wrong", "Authorization": "Bearer metrics-secret"},
        )
        assert both.status_code == 200
        both_alt = await client.get(
            "/metrics",
            headers={"X-Metrics-Token": "metrics-secret", "Authorization": "Bearer wrong"},
        )
        assert both_alt.status_code == 200
    finally:
        settings.metrics_token = previous


async def test_tenant_creation_initializes_budget_rejection_series(client) -> None:
    name = f"budget-series-{uuid.uuid4().hex[:10]}"
    response = await client.post(
        "/api/admin/tenants",
        json={"name": name, "daily_budget_usd": 0.000001, "monthly_budget_usd": 0.000001},
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 201
    token = get_settings().metrics_token
    metrics = await client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {token.get_secret_value()}"} if token else {},
    )
    assert metrics.status_code == 200
    series = [
        line
        for line in metrics.text.splitlines()
        if line.startswith("shg_budget_rejected_total{") and f'tenant="{name}"' in line
    ]
    assert len(series) == 2
    assert all(line.endswith(" 0.0") for line in series)


async def test_chaos_key_is_enforced(client) -> None:
    response = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "server_error"},
        headers={"X-Chaos-Key": "wrong"},
    )
    assert response.status_code == 403
