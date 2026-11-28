from __future__ import annotations

from app.cache import cache_key, eligibility
from app.schemas import ChatCompletionRequest


def request(**overrides) -> ChatCompletionRequest:
    payload = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "cache me"}],
        "temperature": 0,
    }
    payload.update(overrides)
    return ChatCompletionRequest(**payload)


def test_cache_key_is_tenant_and_request_specific() -> None:
    body = request()
    assert cache_key("tenant-a", body) == cache_key("tenant-a", body)
    assert cache_key("tenant-a", body) != cache_key("tenant-b", body)
    assert cache_key("tenant-a", body) != cache_key("tenant-a", request(temperature=0.1))
    assert cache_key("tenant-a", body) != cache_key("tenant-a", request(model="fast-chat"))


def test_eligibility_rules() -> None:
    eligible, reason = eligibility(request(), tenant_cache_enabled=True)
    assert eligible, reason
    assert eligibility(request(temperature=1), tenant_cache_enabled=True)[0] is False
    assert eligibility(request(), tenant_cache_enabled=False)[0] is False
    assert eligibility(request(stream=True), tenant_cache_enabled=True)[0] is False
    assert eligibility(request(deferred=True), tenant_cache_enabled=True)[0] is False
    assert eligibility(request(cache=False), tenant_cache_enabled=True)[0] is False


def test_cache_key_stable_across_field_order() -> None:
    a = ChatCompletionRequest.model_validate(
        {"model": "smart-chat", "temperature": 0, "messages": [{"role": "user", "content": "x"}]}
    )
    b = ChatCompletionRequest.model_validate(
        {"messages": [{"content": "x", "role": "user"}], "temperature": 0, "model": "smart-chat"}
    )
    assert cache_key("t", a) == cache_key("t", b)
