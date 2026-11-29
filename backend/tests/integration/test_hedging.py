"""Production class configuration and hedge behavior through the public API."""

from __future__ import annotations

import json

import pytest
from app.config import get_settings
from app.db import get_session_factory
from app.models import RequestClass
from app.routing.class_config import (
    RequestClassConfigError,
    bootstrap_request_classes,
)
from app.routing.classes import invalidate_class_cache, load_request_classes
from sqlalchemy import select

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
    assert body["gateway"]["billable_tokens"] >= body["usage"]["total_tokens"]
    assert len(body["choices"]) == 1
    request_id = body["id"].removeprefix("chatcmpl-")

    detail = await client.get(f"/api/admin/requests/{request_id}", headers=ADMIN_HEADERS)
    assert detail.status_code == 200, detail.text
    record = detail.json()["request"]
    assert record["hedge_provider"] == "mock-primary"
    assert record["hedge_outcome"] == "cancelled"
    events = detail.json()["events"]
    assert [event["provider"] for event in events] == ["mock-primary", "mock-secondary"]
    assert events[0]["is_hedge"] is False
    assert events[1]["is_hedge"] is True
    assert events[0]["outcome"] == "cancelled"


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
    assert [event["is_hedge"] for event in events] == [False, True]
    assert all(event["outcome"] == "error" for event in events)
