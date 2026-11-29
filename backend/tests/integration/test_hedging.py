"""Production class configuration and hedge behavior through the public API."""

from __future__ import annotations

import json

import pytest
from app.config import get_settings
from app.db import get_session_factory
from app.models import RequestClass, RequestRecord, Tenant, utcnow
from app.routing.class_config import (
    RequestClassConfigError,
    bootstrap_request_classes,
    ensure_default_request_classes,
)
from app.routing.classes import invalidate_class_cache, load_request_classes
from sqlalchemy import delete, select

from tests.conftest import ADMIN_HEADERS, AUTH_HEADERS, CHAOS_HEADERS


def _payload(text: str, *, request_class: str = "interactive") -> dict:
    return {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": text}],
        "temperature": 0,
        "max_tokens": 32,
        "request_class": request_class,
    }


def _class_body(*, hedge: bool, delay: int = 20, max_attempts: int = 2) -> dict:
    return {
        "description": "integration hedge policy",
        "preferences": [
            {"provider": "mock-primary", "priority": 1},
            {"provider": "mock-secondary", "priority": 2},
        ],
        "max_attempts": max_attempts,
        "enabled": True,
        "hedge_enabled": hedge,
        "hedge_delay_ms": delay,
    }


async def test_default_classes_bootstrap_without_demo_seed(client) -> None:
    async with get_session_factory()() as session:
        await session.execute(delete(RequestClass))
        await session.commit()
        created = await ensure_default_request_classes(session)
    assert created == 6
    async with get_session_factory()() as session:
        row = await session.get(RequestClass, "interactive")
        assert row is not None
        assert row.hedge_enabled is False
        assert row.hedge_delay_ms == 250
        names = set((await session.execute(select(RequestClass.name))).scalars().all())
        assert names == {
            "default",
            "standard",
            "interactive",
            "batch",
            "high_reliability",
            "cost_sensitive",
        }


async def test_cost_views_include_billable_hedge_call(client) -> None:
    async with get_session_factory()() as session:
        tenant = (await session.execute(select(Tenant).limit(1))).scalar_one()
        session.add(
            RequestRecord(
                id="hedge-cost-test",
                tenant_id=tenant.id,
                provider="mock-secondary",
                feature="hedge-cost-feature",
                request_class="interactive",
                public_model="smart-chat",
                model="smart-chat",
                status="success",
                completed_at=utcnow(),
                input_tokens=20,
                output_tokens=10,
                total_tokens=30,
                cost_usd=0.10,
                cost_source="gateway_estimate",
                hedge_provider="mock-primary",
                hedge_outcome="success",
                hedge_cost_usd=0.20,
                hedge_input_tokens=12,
                hedge_output_tokens=8,
                hedge_total_tokens=20,
                hedge_cost_source="gateway_estimate",
                routing_outcome="hedged",
                source="live",
            )
        )
        await session.commit()

    costs = (await client.get("/api/admin/costs?window_minutes=60", headers=ADMIN_HEADERS)).json()
    assert costs["totals"]["estimated_cost_usd"] == pytest.approx(0.30)
    assert costs["totals"]["tokens"] == 50
    feature = next(item for item in costs["by_feature"] if item["feature"] == "hedge-cost-feature")
    assert feature["cost_usd"] == pytest.approx(0.30)
    assert feature["tokens"] == 50
    providers = {item["provider"]: item for item in costs["by_provider"]}
    assert providers["mock-secondary"]["requests"] == 1
    assert providers["mock-secondary"]["cost_usd"] == pytest.approx(0.10)
    assert providers["mock-secondary"]["tokens"] == 30
    assert providers["mock-primary"]["requests"] == 1
    assert providers["mock-primary"]["cost_usd"] == pytest.approx(0.20)
    assert providers["mock-primary"]["tokens"] == 20

    overview = (await client.get("/api/admin/overview?window_minutes=60", headers=ADMIN_HEADERS)).json()
    assert overview["totals"]["estimated_cost_usd"] == pytest.approx(0.30)
    assert overview["totals"]["tokens"] == 50
    assert overview["providers"]["mock-primary"]["cost_usd"] == pytest.approx(0.20)
    assert overview["providers"]["mock-primary"]["requests"] == 1

    detail = (await client.get("/api/admin/requests/hedge-cost-test", headers=ADMIN_HEADERS)).json()[
        "request"
    ]
    assert detail["billable_cost_usd"] == pytest.approx(0.30)
    assert detail["billable_tokens"] == 50


async def test_file_configuration_is_validated_persisted_and_restart_safe(client, tmp_path) -> None:
    path = tmp_path / "request-classes.json"
    path.write_text(
        json.dumps(
            {
                "replace": True,
                "classes": [
                    {
                        "name": "team_latency",
                        "description": "secondary first",
                        "preferences": [{"provider": "mock-secondary", "priority": 1}],
                        "max_attempts": 2,
                        "hedging": {"enabled": True, "delay_ms": 25},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    settings = get_settings().model_copy(update={"request_classes_file": str(path)})
    async with get_session_factory()() as session:
        await bootstrap_request_classes(session, settings)
    async with get_session_factory()() as session:
        row = await session.get(RequestClass, "team_latency")
        assert row is not None
        assert row.hedge_enabled is True
        assert row.hedge_delay_ms == 25
        names = (await session.execute(select(RequestClass.name))).scalars().all()
        assert names == ["team_latency"]

    # A restart re-applies the same file without duplicating or mutating it.
    async with get_session_factory()() as session:
        await bootstrap_request_classes(session, settings)
    async with get_session_factory()() as session:
        names = (await session.execute(select(RequestClass.name))).scalars().all()
        assert names == ["team_latency"]


async def test_invalid_file_does_not_partially_apply(client, tmp_path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(
            {
                "classes": [
                    {"name": "would_apply", "description": "first"},
                    {"name": "missing_provider", "preferences": [{"provider": "nope"}]},
                ]
            }
        ),
        encoding="utf-8",
    )
    settings = get_settings().model_copy(update={"request_classes_file": str(path)})
    async with get_session_factory()() as session:
        with pytest.raises(RequestClassConfigError, match="unknown providers"):
            await bootstrap_request_classes(session, settings)
    async with get_session_factory()() as session:
        assert await session.get(RequestClass, "would_apply") is None


async def test_class_configuration_is_visible_to_fresh_worker_sessions(client) -> None:
    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(hedge=True, delay=35, max_attempts=3),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200, configured.text
    for _ in range(2):
        invalidate_class_cache()
        async with get_session_factory()() as session:
            policies = await load_request_classes(session, force=True)
        policy = policies["interactive"]
        assert policy.hedge_enabled is True
        assert policy.hedge_delay_ms == 35
        assert policy.max_attempts == 3
        assert [pref.provider for pref in policy.preferences] == ["mock-primary", "mock-secondary"]


async def test_hedged_request_uses_first_valid_response_and_accounts_loser(client) -> None:
    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(hedge=True, delay=20),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200, configured.text
    injected = await client.post(
        "/internal/chaos",
        json={
            "provider": "mock-primary",
            "mode": "slow",
            "latency_ms": 1000,
            "rate": 1.0,
            "duration_seconds": 60,
        },
        headers=CHAOS_HEADERS,
    )
    assert injected.status_code == 200, injected.text

    response = await client.post(
        "/v1/chat/completions",
        json=_payload("hedged unique request"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gateway"]["provider"] == "mock-secondary"
    assert body["gateway"]["routing_outcome"] == "hedged"
    assert body["gateway"]["attempts"] == 2
    assert body["gateway"]["hedge"]["provider"] == "mock-primary"
    assert body["gateway"]["hedge"]["outcome"] == "cancelled"
    assert body["gateway"]["billable_tokens"] == (
        body["usage"]["total_tokens"] + body["gateway"]["hedge"]["usage"]["total_tokens"]
    )
    assert len(body["choices"]) == 1
    request_id = body["id"].removeprefix("chatcmpl-")

    detail = await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)
    assert detail.status_code == 200, detail.text
    record = detail.json()["request"]
    assert record["hedge_provider"] == "mock-primary"
    assert record["hedge_outcome"] == "cancelled"
    assert record["billable_cost_usd"] == pytest.approx(
        record["cost_usd"] + record["retry_cost_usd"] + record["hedge_cost_usd"]
    )
    assert (
        record["billable_tokens"]
        == record["total_tokens"] + record["retry_total_tokens"] + record["hedge_total_tokens"]
    )
    winner = next(item for item in record["attempt_ledger"] if item["outcome"] == "success")
    assert record["cost_usd"] == pytest.approx(winner["cost"]["usd"])
    assert sum(item["cost"]["usd"] for item in record["attempt_ledger"]) == pytest.approx(
        record["billable_cost_usd"]
    )
    assert sum(item["tokens"]["total"] for item in record["attempt_ledger"]) == record["billable_tokens"]
    events = detail.json()["events"]
    assert [event["provider"] for event in events] == ["mock-primary", "mock-secondary"]
    assert events[0]["is_hedge"] is False
    assert events[1]["is_hedge"] is True
    assert events[0]["outcome"] == "cancelled"


async def test_primary_failure_before_hedge_delay_is_billed_as_a_retry(client) -> None:
    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(hedge=True, delay=100),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200, configured.text
    injected = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "server_error", "rate": 1.0},
        headers=CHAOS_HEADERS,
    )
    assert injected.status_code == 200, injected.text

    response = await client.post(
        "/v1/chat/completions",
        json=_payload("primary fails before hedge delay unique"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gateway"]["provider"] == "mock-secondary"
    assert body["gateway"]["routing_outcome"] == "failover"
    assert body["gateway"]["hedge"] is None
    assert body["gateway"]["cost"]["retry_usd"] > 0
    request_id = body["id"].removeprefix("chatcmpl-")

    detail = (await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)).json()
    record = detail["request"]
    assert record["hedge_provider"] is None
    assert record["hedge_cost_usd"] == 0
    assert record["retry_cost_usd"] > 0
    assert record["retry_provider"] == "mock-primary"
    assert record["billable_cost_usd"] == pytest.approx(
        record["cost_usd"] + record["retry_cost_usd"] + record["hedge_cost_usd"]
    )
    assert [item["outcome"] for item in record["attempt_ledger"]] == ["error", "success"]
    assert all(item["is_hedge"] is False for item in record["attempt_ledger"])
    assert all(event["is_hedge"] is False for event in detail["events"])


async def test_hedging_is_opt_in_and_both_failures_are_bounded(client) -> None:
    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(hedge=False, max_attempts=2),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200
    normal = await client.post(
        "/v1/chat/completions",
        json=_payload("no hedge by default"),
        headers=AUTH_HEADERS,
    )
    assert normal.status_code == 200
    assert normal.json()["gateway"]["hedge"] is None
    assert normal.json()["gateway"]["routing_outcome"] == "primary"

    configured = await client.put(
        "/api/admin/request-classes/interactive",
        json=_class_body(hedge=True, delay=20, max_attempts=2),
        headers=ADMIN_HEADERS,
    )
    assert configured.status_code == 200
    for provider in ("mock-primary", "mock-secondary"):
        injected = await client.post(
            "/internal/chaos",
            json={"provider": provider, "mode": "server_error", "rate": 1.0},
            headers=CHAOS_HEADERS,
        )
        assert injected.status_code == 200
    failed = await client.post(
        "/v1/chat/completions",
        json=_payload("both hedge attempts fail uniquely"),
        headers=AUTH_HEADERS,
    )
    assert failed.status_code >= 500
    listed = (await client.get("/api/admin/requests?limit=10", headers=ADMIN_HEADERS)).json()
    record = next(item for item in listed["items"] if item["status"] == "error")
    detail = await client.get(f"/api/admin/requests/{record['id']}", headers=ADMIN_HEADERS)
    events = detail.json()["events"]
    assert len(events) == 2
    # The primary fails immediately, before the hedge delay, so the second call
    # is an ordinary failover rather than a concurrent hedge leg.
    assert [event["is_hedge"] for event in events] == [False, False]
    assert all(event["outcome"] == "error" for event in events)
    retry = detail.json()["request"]["retry"]
    assert retry["provider"] is None
    assert retry["providers"] == ["mock-primary", "mock-secondary"]
