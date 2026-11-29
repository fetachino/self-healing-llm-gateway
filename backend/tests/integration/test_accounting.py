from __future__ import annotations

import json

import pytest
from app.db import get_session_factory
from app.models import FeatureBudget, ProviderAttempt
from sqlalchemy import select

from tests.conftest import ADMIN_HEADERS, AUTH_HEADERS, CHAOS_HEADERS


def _payload(text: str, **extra: object) -> dict:
    body = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": text}],
        "temperature": 0,
        "max_tokens": 32,
    }
    body.update(extra)
    return body


def _assert_ledger_reconciles(detail: dict) -> None:
    ledger = detail["attempt_ledger"]
    assert sum(item["cost"]["usd"] for item in ledger) == pytest.approx(detail["billable_cost_usd"])
    assert sum(item["tokens"]["total"] for item in ledger) == detail["billable_tokens"]


def _class_body(*, max_attempts: int = 2) -> dict:
    return {
        "description": "accounting test policy",
        "preferences": [
            {"provider": "mock-primary", "priority": 1},
            {"provider": "mock-secondary", "priority": 2},
        ],
        "max_attempts": max_attempts,
        "enabled": True,
        "hedge_enabled": False,
        "hedge_delay_ms": 20,
    }


async def test_successful_request_has_attempt_ledger_and_pricing_provenance(client) -> None:
    response = await client.post(
        "/v1/chat/completions",
        json=_payload("accounting success unique"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    request_id = body["id"].removeprefix("chatcmpl-")
    assert body["gateway"]["cost"]["pricing_version"]
    assert body["gateway"]["billable_cost_usd"] == pytest.approx(body["gateway"]["cost"]["usd"])

    detail = (await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)).json()["request"]
    ledger = detail["attempt_ledger"]
    assert len(ledger) == 1
    assert ledger[0]["outcome"] == "success"
    assert ledger[0]["provider"] == body["gateway"]["provider"]
    assert ledger[0]["cost"]["pricing_version"]
    assert ledger[0]["tokens"]["total"] == body["usage"]["total_tokens"]
    assert detail["billable_cost_usd"] == pytest.approx(body["gateway"]["billable_cost_usd"])
    _assert_ledger_reconciles(detail)


async def test_streaming_success_persists_usage_cost_and_attempt(client) -> None:
    final: dict | None = None
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json=_payload("streaming accounting unique", stream=True),
        headers=AUTH_HEADERS,
    ) as response:
        assert response.status_code == 200, await response.aread()
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            data = line.removeprefix("data: ")
            if data == "[DONE]":
                break
            event = json.loads(data)
            if event.get("usage") and event.get("gateway"):
                final = event
    assert final is not None
    assert final["usage"]["total_tokens"] > 0
    assert final["gateway"]["provider"] == "mock-primary"
    request_id = final["gateway"]["request_id"]
    detail = (await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)).json()["request"]
    assert detail["streamed"] is True
    assert detail["status"] == "success"
    assert detail["billable_tokens"] == final["usage"]["total_tokens"]
    assert detail["billable_cost_usd"] == pytest.approx(final["gateway"]["cost"]["usd"])
    assert len(detail["attempt_ledger"]) == 1
    assert detail["attempt_ledger"][0]["outcome"] == "success"
    assert detail["attempt_ledger"][0]["cost"]["usd"] == pytest.approx(detail["billable_cost_usd"])


async def test_successful_retry_is_billed_at_request_and_attempt_levels(client) -> None:
    injected = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "server_error", "rate": 1.0},
        headers=CHAOS_HEADERS,
    )
    assert injected.status_code == 200, injected.text

    response = await client.post(
        "/v1/chat/completions",
        json=_payload("accounting retry success unique"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    request_id = body["id"].removeprefix("chatcmpl-")
    assert body["gateway"]["provider"] == "mock-secondary"
    assert body["gateway"]["cost"]["retry_usd"] > 0
    assert body["gateway"]["cost"]["pricing_version"]
    assert body["gateway"]["billable_cost_usd"] == pytest.approx(
        body["gateway"]["cost"]["usd"] + body["gateway"]["cost"]["retry_usd"]
    )

    detail = (await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)).json()["request"]
    assert detail["retry"]["cost_usd"] > 0
    assert detail["retry"]["provider"] == "mock-primary"
    assert detail["retry"]["providers"] == ["mock-primary"]
    assert detail["pricing_version"]
    assert detail["billable_cost_usd"] == pytest.approx(
        detail["cost_usd"] + detail["retry_cost_usd"] + detail["hedge_cost_usd"]
    )
    assert [item["outcome"] for item in detail["attempt_ledger"]] == ["error", "success"]
    _assert_ledger_reconciles(detail)


async def test_failed_retries_are_recorded_and_charged_as_estimated_cost(client) -> None:
    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(max_attempts=2),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200, configured.text
    for provider in ("mock-primary", "mock-secondary"):
        injected = await client.post(
            "/internal/chaos",
            json={"provider": provider, "mode": "server_error", "rate": 1.0},
            headers=CHAOS_HEADERS,
        )
        assert injected.status_code == 200, injected.text

    failed = await client.post(
        "/v1/chat/completions",
        json=_payload("accounting failure unique", request_class="interactive"),
        headers=AUTH_HEADERS,
    )
    assert failed.status_code >= 500, failed.text
    listed = (await client.get("/api/admin/requests?limit=10", headers=ADMIN_HEADERS)).json()
    record = next(item for item in listed["items"] if item["status"] == "error")
    detail = (await client.get(f"/api/admin/requests/{record['id']}", headers=ADMIN_HEADERS)).json()[
        "request"
    ]
    assert len(detail["attempt_ledger"]) == 2
    assert all(item["outcome"] == "error" for item in detail["attempt_ledger"])
    assert detail["retry"]["cost_usd"] > 0
    assert detail["cost_source"] == "gateway_estimate"
    assert detail["billable_cost_usd"] == pytest.approx(detail["retry"]["cost_usd"])
    assert detail["billable_tokens"] == pytest.approx(detail["retry"]["tokens"])
    assert detail["retry"]["provider"] is None
    assert detail["retry"]["providers"] == ["mock-primary", "mock-secondary"]
    _assert_ledger_reconciles(detail)

    costs = (await client.get("/api/admin/costs?window_minutes=60", headers=ADMIN_HEADERS)).json()
    providers = {item["provider"]: item for item in costs["by_provider"]}
    assert "multiple" not in providers
    assert providers["mock-primary"]["cost_usd"] > 0
    assert providers["mock-secondary"]["cost_usd"] > 0

    async with get_session_factory()() as session:
        rows = (
            (await session.execute(select(ProviderAttempt).where(ProviderAttempt.request_id == record["id"])))
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert all(row.cost_source == "gateway_estimate" for row in rows)


async def test_feature_budget_blocks_before_upstream_and_is_scope_isolated(client) -> None:
    tenants = (await client.get("/api/admin/tenants", headers=ADMIN_HEADERS)).json()["tenants"]
    tenant = tenants[0]
    blocked = await client.put(
        f"/api/admin/tenants/{tenant['id']}/features/feature-guard",
        json={"daily_budget_usd": 0.0},
        headers=ADMIN_HEADERS,
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["features"][0]["budgets"]["day"]["limit_usd"] == 0.0

    response = await client.post(
        "/v1/chat/completions",
        json=_payload("feature budget unique", feature="feature-guard"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 402, response.text
    error = response.json()["error"]
    assert error["details"]["scope"] == "feature_day"
    assert error["details"]["feature"] == "feature-guard"

    allowed = await client.post(
        "/v1/chat/completions",
        json=_payload("another feature unique", feature="feature-allowed"),
        headers=AUTH_HEADERS,
    )
    assert allowed.status_code == 200, allowed.text

    # An omitted feature is normalized to "default" in the ledger, so a
    # "default" budget must govern that traffic at admission too.
    default_budget = await client.put(
        f"/api/admin/tenants/{tenant['id']}/features/default",
        json={"daily_budget_usd": 0.0},
        headers=ADMIN_HEADERS,
    )
    assert default_budget.status_code == 200, default_budget.text
    unattributed = await client.post(
        "/v1/chat/completions",
        json=_payload("no feature attribution unique"),
        headers=AUTH_HEADERS,
    )
    assert unattributed.status_code == 402, unattributed.text
    assert unattributed.json()["error"]["details"]["feature"] == "default"
    removed = await client.delete(
        f"/api/admin/tenants/{tenant['id']}/features/default",
        headers=ADMIN_HEADERS,
    )
    assert removed.status_code == 200, removed.text

    async with get_session_factory()() as session:
        limits = (await session.execute(select(FeatureBudget))).scalars().all()
    assert [(row.feature, row.daily_budget_usd) for row in limits] == [("feature-guard", 0.0)]


async def test_tenant_admin_can_update_budgets_and_rejects_negative_limits(client) -> None:
    tenants = (await client.get("/api/admin/tenants", headers=ADMIN_HEADERS)).json()["tenants"]
    tenant = tenants[0]
    updated = await client.patch(
        f"/api/admin/tenants/{tenant['id']}",
        json={"daily_budget_usd": 12.5, "monthly_budget_usd": 250.0},
        headers=ADMIN_HEADERS,
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["daily_budget_usd"] == 12.5
    assert body["budgets"]["day"]["limit_usd"] == 12.5

    invalid = await client.patch(
        f"/api/admin/tenants/{tenant['id']}",
        json={"daily_budget_usd": -1},
        headers=ADMIN_HEADERS,
    )
    assert invalid.status_code == 422

    null_field = await client.patch(
        f"/api/admin/tenants/{tenant['id']}",
        json={"rate_limit_rpm": None},
        headers=ADMIN_HEADERS,
    )
    assert null_field.status_code == 400
