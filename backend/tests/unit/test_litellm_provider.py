"""Wire-level tests for the LiteLLM provider family against a local mock upstream."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from app.errors import ErrorClass, GatewayError
from app.providers.base import Deployment, ProviderRequest
from app.providers.litellm_provider import LiteLLMProvider, _to_result, _usage_from


class _Upstream:
    def __init__(self) -> None:
        self.status = 200
        self.payload: Any = _success_payload()
        self.raw_body: bytes | None = None
        self.delay_seconds = 0.0
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "json": json.loads(body or b"{}"),
                    }
                )
                if outer.delay_seconds:
                    time.sleep(outer.delay_seconds)
                data = outer.raw_body if outer.raw_body is not None else json.dumps(outer.payload).encode()
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _success_payload() -> dict[str, Any]:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-4o-mini-2024-07-18",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello from the mock upstream"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


@pytest.fixture
def upstream() -> Any:
    server = _Upstream()
    try:
        yield server
    finally:
        server.close()


def _deployment(upstream: _Upstream, model: str = "openai/gpt-4o-mini") -> Deployment:
    return Deployment(
        id="mock-deployment",
        name="mock-openai",
        kind="litellm",
        public_model="smart-chat",
        model=model.split("/", 1)[-1],
        litellm_model=model,
        api_base=upstream.base_url,
        api_key_env="TEST_UPSTREAM_KEY",
        priority=1,
        weight=1.0,
        timeout_seconds=2.0,
        input_price_per_mtok=0.15,
        output_price_per_mtok=0.6,
        context_window=128000,
        supports_streaming=True,
        supports_tools=True,
    )


def _request(timeout: float = 2.0) -> ProviderRequest:
    return ProviderRequest(
        messages=[{"role": "user", "content": "hello"}],
        model="smart-chat",
        timeout_seconds=timeout,
        max_tokens=32,
    )


async def test_litellm_success_parses_usage_and_sends_bearer_key(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test-secret")
    result = await LiteLLMProvider().complete(_deployment(upstream), _request())
    assert result.content == "hello from the mock upstream"
    assert result.usage.input_tokens == 11
    assert result.usage.output_tokens == 7
    assert result.usage.total_tokens == 18
    assert result.usage.estimated is False
    assert len(upstream.requests) == 1
    sent = upstream.requests[0]
    assert sent["path"].endswith("/chat/completions")
    assert sent["headers"]["authorization"] == "Bearer sk-test-secret"
    assert sent["json"]["model"] == "gpt-4o-mini"


async def test_litellm_authentication_failure_is_not_retryable(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-bad")
    upstream.status = 401
    upstream.payload = {"error": {"message": "invalid key", "type": "invalid_request_error"}}
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request())
    assert caught.value.error_class is ErrorClass.AUTH
    assert caught.value.retryable is False
    assert "sk-bad" not in str(caught.value)


async def test_litellm_rate_limit_is_retryable(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test")
    upstream.status = 429
    upstream.payload = {"error": {"message": "slow down", "type": "rate_limit_error"}}
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request())
    assert caught.value.error_class is ErrorClass.RATE_LIMIT
    assert caught.value.retryable is True


async def test_litellm_server_error_is_retryable(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test")
    upstream.status = 500
    upstream.payload = {"error": {"message": "upstream exploded"}}
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request())
    assert caught.value.error_class is ErrorClass.SERVER_ERROR
    assert caught.value.retryable is True


async def test_litellm_malformed_success_body_is_normalized(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test")
    upstream.raw_body = b"{not-json"
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request())
    # LiteLLM surfaces an unparseable 2xx body as an upstream API error; it is
    # normalized as retryable rather than leaking a raw decoder exception.
    assert caught.value.error_class in {ErrorClass.UNKNOWN, ErrorClass.SERVER_ERROR}
    assert caught.value.retryable is True


async def test_litellm_timeout_is_classified(upstream, monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test")
    upstream.delay_seconds = 0.6
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request(timeout=0.15))
    assert caught.value.error_class is ErrorClass.TIMEOUT
    assert caught.value.retryable is True


async def test_litellm_connection_outage_is_normalized(monkeypatch) -> None:
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "sk-test")
    # Port 1 is never served; connecting yields a connection refusal on loopback.
    port = 1
    deployment = Deployment(
        id="down",
        name="mock-down",
        kind="litellm",
        public_model="smart-chat",
        model="gpt-4o-mini",
        litellm_model="openai/gpt-4o-mini",
        api_base=f"http://127.0.0.1:{port}/v1",
        api_key_env="TEST_UPSTREAM_KEY",
        priority=1,
        weight=1.0,
        timeout_seconds=1.5,
        input_price_per_mtok=0.15,
        output_price_per_mtok=0.6,
        context_window=128000,
        supports_streaming=True,
        supports_tools=True,
    )
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(deployment, _request(timeout=1.5))
    # A refused/dropped loopback connection can surface as either a connection
    # error or a timeout depending on the platform network stack; both are
    # transient and must remain retryable.
    assert caught.value.error_class in {ErrorClass.CONNECTION, ErrorClass.TIMEOUT}
    assert caught.value.retryable is True


async def test_litellm_missing_credentials_fail_before_network(upstream, monkeypatch) -> None:
    monkeypatch.delenv("TEST_UPSTREAM_KEY", raising=False)
    with pytest.raises(GatewayError) as caught:
        await LiteLLMProvider().complete(_deployment(upstream), _request())
    assert caught.value.error_class is ErrorClass.AUTH
    assert caught.value.status_code == 503
    assert upstream.requests == []


def test_usage_extracts_openai_cached_tokens_and_reported_cost() -> None:
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=20,
        total_tokens=120,
        prompt_tokens_details={"cached_tokens": 32},
        cost=0.0042,
    )
    parsed = _usage_from(usage)
    assert parsed.input_tokens == 100
    assert parsed.output_tokens == 20
    assert parsed.total_tokens == 120
    assert parsed.cached_input_tokens == 32
    assert parsed.provider_cost_usd == pytest.approx(0.0042)
    assert parsed.estimated is False


def test_usage_falls_back_to_anthropic_cache_read_counter() -> None:
    usage = SimpleNamespace(
        prompt_tokens=80,
        completion_tokens=10,
        total_tokens=90,
        cache_read_input_tokens=17,
    )
    parsed = _usage_from(usage)
    assert parsed.cached_input_tokens == 17
    assert parsed.provider_cost_usd is None


def test_to_result_prefers_litellm_hidden_response_cost() -> None:
    response = SimpleNamespace(
        id="chatcmpl-cost",
        model="claude-3-5-haiku-latest",
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="OK", tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=2, total_tokens=14),
        _hidden_params={"response_cost": 0.00031},
    )
    result = _to_result(
        _deployment(SimpleNamespace(base_url="http://127.0.0.1:1/v1")),  # type: ignore[arg-type]
        _request(),
        response,
    )
    assert result.usage.provider_cost_usd == pytest.approx(0.00031)
    assert result.usage.estimated is False
    assert result.model == "claude-3-5-haiku-latest"
