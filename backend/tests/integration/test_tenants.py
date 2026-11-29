"""Tenant provisioning and tenant-scoped credential behavior."""

from __future__ import annotations

from uuid import uuid4

from tests.conftest import ADMIN_HEADERS, AUTH_HEADERS

PAYLOAD = {
    "model": "smart-chat",
    "messages": [{"role": "user", "content": "Say ready."}],
    "temperature": 0,
    "max_tokens": 8,
}


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_tenant_and_key_lifecycle_with_shared_rate_limit(client) -> None:
    name = f"tenant-{uuid4().hex[:10]}"
    created = await client.post(
        "/api/admin/tenants",
        headers=ADMIN_HEADERS,
        json={"name": name, "rate_limit_rpm": 2, "cache_enabled": False},
    )
    assert created.status_code == 201, created.text
    tenant = created.json()
    assert tenant["name"] == name
    assert tenant["is_active"] is True
    assert tenant["rate_limit_rpm"] == 2

    duplicate = await client.post("/api/admin/tenants", headers=ADMIN_HEADERS, json={"name": name})
    assert duplicate.status_code == 400

    first = await client.post(
        f"/api/admin/tenants/{tenant['id']}/keys", headers=ADMIN_HEADERS, json={"name": "primary"}
    )
    assert first.status_code == 201, first.text
    first_key = first.json()["api_key"]
    assert first_key.startswith("shg_live_")
    assert "key_hash" not in first.json()

    second = await client.post(
        f"/api/admin/tenants/{tenant['id']}/keys", headers=ADMIN_HEADERS, json={"name": "rotation"}
    )
    assert second.status_code == 201, second.text
    second_key = second.json()["api_key"]
    assert second_key != first_key

    listed = await client.get(f"/api/admin/tenants/{tenant['id']}/keys", headers=ADMIN_HEADERS)
    assert listed.status_code == 200
    body = listed.json()
    assert len(body["keys"]) == 2
    assert all("api_key" not in item for item in body["keys"])
    assert all(item["revoked_at"] is None for item in body["keys"])

    # Two keys for one tenant share one allowance. A key must not multiply the
    # tenant limit.
    first_call = await client.post("/v1/chat/completions", headers=bearer(first_key), json=PAYLOAD)
    second_call = await client.post("/v1/chat/completions", headers=bearer(first_key), json=PAYLOAD)
    assert first_call.status_code == 200
    assert second_call.status_code == 200
    limited = await client.post("/v1/chat/completions", headers=bearer(second_key), json=PAYLOAD)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"
    assert "tenant" in limited.json()["error"]["message"]

    revoked = await client.delete(
        f"/api/admin/tenants/{tenant['id']}/keys/{second.json()['id']}", headers=ADMIN_HEADERS
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    rejected = await client.post("/v1/chat/completions", headers=bearer(second_key), json=PAYLOAD)
    assert rejected.status_code == 401

    # An unrelated tenant remains unaffected.
    assert (await client.post("/v1/chat/completions", headers=AUTH_HEADERS, json=PAYLOAD)).status_code == 200


async def test_unknown_tenant_key_routes_return_not_found(client) -> None:
    missing = f"missing-{uuid4().hex}"
    key = await client.post(f"/api/admin/tenants/{missing}/keys", headers=ADMIN_HEADERS, json={"name": "x"})
    assert key.status_code == 404
    listed = await client.get(f"/api/admin/tenants/{missing}/keys", headers=ADMIN_HEADERS)
    assert listed.status_code == 404
