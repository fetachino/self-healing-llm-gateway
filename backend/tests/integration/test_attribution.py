"""Attribution, class selection, cache savings and tenant isolation end to end."""

from __future__ import annotations

from typing import Any

from app.db import get_session_factory
from app.models import ApiKey, Tenant
from app.security import generate_api_key

from tests.conftest import ADMIN_HEADERS, AUTH_HEADERS, CHAOS_HEADERS


def _payload(content: str, *, feature: str = "default", request_class: str = "default") -> dict[str, Any]:
    return {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": 64,
        "feature": feature,
        "request_class": request_class,
    }


async def _tenant_key(name: str) -> tuple[str, str]:
    plaintext, prefix, hashed = generate_api_key()
    async with get_session_factory()() as session:
        tenant = Tenant(name=name)
        session.add(tenant)
        await session.flush()
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name=f"{name} key",
                key_prefix=prefix,
                key_hash=hashed,
            )
        )
        await session.commit()
        return tenant.id, plaintext


async def test_attribution_round_trip_and_cache_hit_keep_provenance(client) -> None:
    first = await client.post(
        "/v1/chat/completions",
        json=_payload("attribution one", feature="checkout", request_class="interactive"),
        headers=AUTH_HEADERS,
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["gateway"]["provider"] == "mock-primary"
    assert body["model"] == "smart-chat"
    assert body["gateway"]["served_model"] == "mock-primary-v1"
    assert body["gateway"]["feature"] == "checkout"
    assert body["gateway"]["request_class"] == "interactive"
    assert "class=interactive" in body["gateway"]["routing_reason"]
    assert first.headers["X-Gateway-Feature"] == "checkout"
    assert first.headers["X-Gateway-Request-Class"] == "interactive"

    second = await client.post(
        "/v1/chat/completions",
        json=_payload("attribution one", feature="search", request_class="interactive"),
        headers=AUTH_HEADERS,
    )
    assert second.status_code == 200, second.text
    assert second.headers["X-Gateway-Cache"] == "hit"
    assert second.json()["gateway"]["feature"] == "search"
    assert second.json()["gateway"]["request_class"] == "interactive"
    assert "selected=cache" in second.json()["gateway"]["routing_reason"]

    usage = (await client.get("/v1/usage", headers=AUTH_HEADERS)).json()
    assert usage["totals"]["requests"] == 2
    assert usage["totals"]["cache_savings_usd"] > 0
    features = {row["feature"]: row for row in usage["by_feature"]}
    assert set(features) == {"checkout", "search"}
    assert features["search"]["cache_savings_usd"] > 0
    assert {row["request_class"] for row in usage["by_request_class"]} == {"interactive"}
    assert usage["by_provider"][0]["provider"] == "mock-primary"

    costs = (await client.get("/api/admin/costs", headers=ADMIN_HEADERS)).json()
    assert {row["feature"] for row in costs["by_feature"]} == {"checkout", "search"}
    assert {row["request_class"] for row in costs["by_request_class"]} == {"interactive"}
    assert costs["totals"]["cache_savings_usd"] > 0


async def test_class_preferences_select_distinct_providers(client) -> None:
    expected = {
        "interactive": "mock-primary",
        "high_reliability": "mock-secondary",
        "batch": "mock-tertiary",
        "cost_sensitive": "mock-tertiary",
    }
    for request_class, provider in expected.items():
        response = await client.post(
            "/v1/chat/completions",
            json=_payload(f"class {request_class}", request_class=request_class),
            headers=AUTH_HEADERS,
        )
        assert response.status_code == 200, response.text
        assert response.json()["gateway"]["provider"] == provider
        assert request_class in response.json()["gateway"]["routing_reason"]


async def test_unknown_class_and_invalid_feature_are_rejected_without_routing(client) -> None:
    unknown = await client.post(
        "/v1/chat/completions",
        json=_payload("unknown class", request_class="not-configured"),
        headers=AUTH_HEADERS,
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "unknown_request_class"

    invalid = await client.post(
        "/v1/chat/completions",
        json=_payload("invalid feature", feature="bad feature with spaces"),
        headers=AUTH_HEADERS,
    )
    assert invalid.status_code == 422


async def test_class_max_attempts_are_applied(client) -> None:
    for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
        injected = await client.post(
            "/internal/chaos",
            json={"provider": provider, "mode": "server_error", "rate": 1.0},
            headers=CHAOS_HEADERS,
        )
        assert injected.status_code == 200, injected.text

    interactive = await client.post(
        "/v1/chat/completions",
        json=_payload("interactive failures", feature="interactive-fail", request_class="interactive"),
        headers=AUTH_HEADERS,
    )
    assert interactive.status_code >= 500

    default = await client.post(
        "/v1/chat/completions",
        json=_payload("default failures", feature="default-fail", request_class="default"),
        headers=AUTH_HEADERS,
    )
    assert default.status_code >= 500

    listed = (await client.get("/api/admin/requests?limit=10", headers=ADMIN_HEADERS)).json()
    by_feature = {row["feature"]: row for row in listed["items"]}
    assert by_feature["interactive-fail"]["request_class"] == "interactive"
    assert by_feature["interactive-fail"]["retry_count"] == 1
    assert by_feature["default-fail"]["retry_count"] == 3
    assert by_feature["interactive-fail"]["routing_reason"]


async def test_admin_can_assign_validated_class_preferences(client) -> None:
    created = await client.put(
        "/api/admin/request-classes/team_priority",
        json={
            "description": "Secondary first for a specific team",
            "preferences": [{"provider": "mock-secondary", "priority": 1, "weight": 2}],
            "max_attempts": 2,
            "enabled": True,
        },
        headers=ADMIN_HEADERS,
    )
    assert created.status_code == 200, created.text
    assert created.json()["preferences"][0]["provider"] == "mock-secondary"

    response = await client.post(
        "/v1/chat/completions",
        json=_payload("team class", request_class="team_priority"),
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    assert response.json()["gateway"]["provider"] == "mock-secondary"
    assert "class=team_priority" in response.json()["gateway"]["routing_reason"]

    invalid = await client.put(
        "/api/admin/request-classes/broken",
        json={"description": "", "preferences": [{"provider": "missing-provider"}]},
        headers=ADMIN_HEADERS,
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_request_class"

    classes = (await client.get("/api/admin/request-classes", headers=ADMIN_HEADERS)).json()
    assert "team_priority" in {row["name"] for row in classes["classes"]}


async def test_client_cannot_supply_provider_or_routing_metadata(client) -> None:
    direct = _payload("direct provider override")
    direct["provider"] = "mock-tertiary"
    response = await client.post("/v1/chat/completions", json=direct, headers=AUTH_HEADERS)
    assert response.status_code == 422

    metadata = _payload("metadata override")
    metadata["metadata"] = {"request_class": "batch", "provider": "mock-tertiary"}
    response = await client.post("/v1/chat/completions", json=metadata, headers=AUTH_HEADERS)
    assert response.status_code == 422


async def test_request_class_cannot_bypass_an_open_breaker(client) -> None:
    injected = await client.post(
        "/internal/chaos",
        json={"provider": "mock-primary", "mode": "server_error", "rate": 1.0},
        headers=CHAOS_HEADERS,
    )
    assert injected.status_code == 200, injected.text

    for index in range(10):
        response = await client.post(
            "/v1/chat/completions",
            json=_payload(f"breaker warmup {index}", feature="breaker-warmup"),
            headers=AUTH_HEADERS,
        )
        assert response.status_code == 200, response.text

    interactive = await client.post(
        "/v1/chat/completions",
        json=_payload("class after breaker", feature="class-open", request_class="interactive"),
        headers=AUTH_HEADERS,
    )
    assert interactive.status_code == 200, interactive.text
    assert interactive.json()["gateway"]["provider"] == "mock-secondary"
    assert "class=interactive" in interactive.json()["gateway"]["routing_reason"]


async def test_tenant_usage_and_admin_filters_cannot_cross_tenants(client) -> None:
    first_id, first_key = await _tenant_key("Attribution Tenant A")
    second_id, second_key = await _tenant_key("Attribution Tenant B")
    first_headers = {"Authorization": f"Bearer {first_key}"}
    second_headers = {"Authorization": f"Bearer {second_key}"}

    a = await client.post(
        "/v1/chat/completions",
        json=_payload("tenant a", feature="alpha"),
        headers=first_headers,
    )
    b = await client.post(
        "/v1/chat/completions",
        json=_payload("tenant b", feature="beta"),
        headers=second_headers,
    )
    assert a.status_code == b.status_code == 200

    usage_a = (await client.get("/v1/usage", headers=first_headers)).json()
    usage_b = (await client.get("/v1/usage", headers=second_headers)).json()
    assert {row["feature"] for row in usage_a["by_feature"]} == {"alpha"}
    assert {row["feature"] for row in usage_b["by_feature"]} == {"beta"}
    assert usage_a["totals"]["requests"] == 1
    assert usage_b["totals"]["requests"] == 1

    cross = (await client.get("/v1/usage?feature=beta", headers=first_headers)).json()
    assert cross["totals"]["requests"] == 0
    assert cross["recent"] == []

    admin_a = (await client.get(f"/api/admin/costs?tenant_id={first_id}", headers=ADMIN_HEADERS)).json()
    assert {row["feature"] for row in admin_a["by_feature"]} == {"alpha"}
    assert {row["tenant"] for row in admin_a["by_tenant"]} == {"Attribution Tenant A"}
    assert len(admin_a["tenants"]) >= 2

    requests_a = (await client.get("/api/admin/requests?feature=alpha", headers=ADMIN_HEADERS)).json()
    assert requests_a["total"] == 1
    assert requests_a["items"][0]["tenant_id"] == first_id
    assert requests_a["items"][0]["tenant_id"] != second_id
