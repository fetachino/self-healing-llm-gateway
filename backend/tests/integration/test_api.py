from __future__ import annotations

import asyncio

import pytest

from tests.conftest import ADMIN_HEADERS, AUTH_HEADERS, CHAOS_HEADERS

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


async def test_idempotent_replay(client) -> None:
    headers = {**AUTH_HEADERS, "Idempotency-Key": "test-idempotency-1"}
    first = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    second = await client.post("/v1/chat/completions", json=PAYLOAD, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert second.headers["Idempotency-Replayed"] == "true"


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
            assert poll.json()["object"] == "chat.completion"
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
    metrics = await client.get("/metrics")
    assert "shg_requests_total" in metrics.text
    assert "shg_circuit_breaker_state" in metrics.text


async def test_chaos_key_is_enforced(client) -> None:
    response = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "server_error"},
        headers={"X-Chaos-Key": "wrong"},
    )
    assert response.status_code == 403
