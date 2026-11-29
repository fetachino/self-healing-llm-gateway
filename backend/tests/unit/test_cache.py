from __future__ import annotations

from app.cache import cache_key, eligibility
from app.schemas import ChatCompletionRequest


def _request(**overrides: object) -> ChatCompletionRequest:
    payload: dict[str, object] = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0,
    }
    payload.update(overrides)
    return ChatCompletionRequest(**payload)


def test_cache_key_changes_with_logit_bias() -> None:
    baseline = _request()
    biased = _request(logit_bias={"123": -100.0})
    assert cache_key("tenant-a", baseline) != cache_key("tenant-a", biased)


def test_cache_key_is_tenant_scoped() -> None:
    request = _request()
    assert cache_key("tenant-a", request) != cache_key("tenant-b", request)


def test_zero_temperature_requests_with_logit_bias_are_cacheable() -> None:
    eligible, reason = eligibility(_request(logit_bias={"123": 5.0}), tenant_cache_enabled=True)
    assert (eligible, reason) == (True, "eligible")


def test_seed_allows_cache_with_unspecified_temperature() -> None:
    eligible, reason = eligibility(_request(temperature=None, seed=7), tenant_cache_enabled=True)
    assert (eligible, reason) == (True, "eligible")


def test_unspecified_temperature_without_seed_is_not_cacheable() -> None:
    eligible, reason = eligibility(_request(temperature=None), tenant_cache_enabled=True)
    assert (eligible, reason) == (False, "temperature_unspecified")
