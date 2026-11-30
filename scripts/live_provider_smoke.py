"""Opt-in live commercial-provider smoke test through the running gateway.

CI never runs this: it makes real, billable provider calls. It exercises the
public OpenAI-compatible endpoint, admin enable/disable, routing, usage, cost,
error normalization and optional streaming. A provider is only reported as LIVE
PASS after the gateway returned a real completion from that provider.

    SHG_LIVE_PROVIDER_SMOKE=1
    SHG_GATEWAY_URL=http://localhost:8000
    SHG_ADMIN_API_KEY=... SHG_API_KEY=...
    OPENAI_API_KEY=...
      python scripts/live_provider_smoke.py

Optional: SHG_LIVE_PROVIDER=openai|anthropic|gemini, SHG_LIVE_STREAM=1,
SHG_LIVE_COST_BUDGET_USD=0.05, SHG_LIVE_MAX_TOKENS=16.
No credential is printed or written. Exit codes: 0 pass/skip, 1 failed.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from uuid import uuid4

import httpx


@dataclass(frozen=True)
class LiveCase:
    provider: str
    deployment: str
    model: str
    key_env: str


# One request only, with a fixed prompt. These deliberately conservative prices
# are an upper bound for the three supported small models, so the preflight
# estimate cannot silently understate spend if a list price rises.
MAX_PROMPT_TOKENS = 512
CONSERVATIVE_INPUT_USD_PER_MTOK = 10.0
CONSERVATIVE_OUTPUT_USD_PER_MTOK = 30.0
MAX_LIVE_BUDGET_USD = 0.10

CASES = {
    "openai": LiveCase("openai", "litellm-openai", "openai/gpt-4o-mini", "OPENAI_API_KEY"),
    "anthropic": LiveCase(
        "anthropic",
        "litellm-anthropic",
        "anthropic/claude-3-5-haiku-latest",
        "ANTHROPIC_API_KEY",
    ),
    "gemini": LiveCase("gemini", "litellm-gemini", "gemini/gemini-2.0-flash", "GEMINI_API_KEY"),
}


class SmokeFailure(RuntimeError):
    pass


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    error = payload.get("error", payload)
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)[:300]
    return str(error)[:300]


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


def preflight_budget(budget: float, max_tokens: int) -> float:
    """Reject a live run whose worst-case estimate exceeds the stated budget.

    The smoke sends exactly one request with a short fixed prompt, so this bound
    is conservative rather than a forecast. It is checked before any network
    call, unlike the observed-cost assertion after the call.
    """
    if budget <= 0:
        raise SmokeFailure("SHG_LIVE_COST_BUDGET_USD must be positive")
    if budget > MAX_LIVE_BUDGET_USD:
        raise SmokeFailure(
            f"SHG_LIVE_COST_BUDGET_USD must not exceed ${MAX_LIVE_BUDGET_USD:.2f} for one smoke request"
        )
    worst_case = (
        MAX_PROMPT_TOKENS * CONSERVATIVE_INPUT_USD_PER_MTOK
        + max_tokens * CONSERVATIVE_OUTPUT_USD_PER_MTOK
    ) / 1_000_000
    if worst_case > budget:
        raise SmokeFailure(
            f"worst-case estimate ${worst_case:.6f} exceeds budget ${budget:.6f}; "
            "raise the budget or lower SHG_LIVE_MAX_TOKENS"
        )
    return worst_case


def _select_case() -> LiveCase | None:
    requested = os.environ.get("SHG_LIVE_PROVIDER", "").strip().lower()
    if requested:
        case = CASES.get(requested)
        if case is None:
            print(f"skipped: unknown SHG_LIVE_PROVIDER={requested!r} (choose {sorted(CASES)})")
            return None
        if not os.environ.get(case.key_env):
            print(f"skipped: {case.key_env} is not set for {requested}")
            return None
        return case
    for case in CASES.values():
        if os.environ.get(case.key_env):
            return case
    print("skipped: no OPENAI_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY is set")
    return None


def _ensure_class(client: httpx.Client, admin: dict[str, str], case: LiveCase) -> str:
    # A unique name cannot clobber an operator class with the same purpose; the
    # cleanup path can therefore always delete exactly the class it created.
    name = f"live-smoke-{case.provider}-{uuid4().hex[:8]}"
    response = client.put(
        f"/api/admin/request-classes/{name}",
        headers=admin,
        json={
            "description": "Temporary class created by the opt-in live smoke test",
            "enabled": True,
            "preferences": [{"provider": case.deployment, "priority": 1, "weight": 1.0}],
            "max_attempts": 1,
            "hedge_enabled": False,
        },
    )
    _check(
        response.status_code in (200, 201),
        f"could not create smoke class: {_error_text(response)}",
    )
    return name


def _enable(client: httpx.Client, admin: dict[str, str], case: LiveCase) -> None:
    response = client.patch(
        f"/api/admin/providers/{case.deployment}", headers=admin, json={"enabled": True}
    )
    _check(
        response.status_code == 200,
        f"could not enable provider: {_error_text(response)}",
    )


def _restore(client: httpx.Client, admin: dict[str, str], case: LiveCase, previous: bool) -> None:
    client.patch(
        f"/api/admin/providers/{case.deployment}",
        headers=admin,
        json={"enabled": previous},
    )


def _run_completion(
    client: httpx.Client, api_key: str, class_name: str, max_tokens: int, stream: bool
) -> tuple[dict, dict]:
    body = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "request_class": class_name,
        "feature": "live-provider-smoke",
        "stream": stream,
    }
    headers = _headers(api_key)
    if stream:
        with client.stream("POST", "/v1/chat/completions", headers=headers, json=body) as response:
            if response.status_code != 200:
                response.read()
                raise SmokeFailure(
                    f"streaming HTTP {response.status_code}: {_error_text(response)}"
                )
            text = "".join(response.iter_text())
            response_headers = dict(response.headers)
        _check("data: [DONE]" in text, "stream did not terminate with [DONE]")
        chunks = [
            line[6:]
            for line in text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        _check(bool(chunks), "stream contained no chunks")
        content = ""
        gateway: dict = {}
        usage: dict = {}
        for chunk in chunks:
            payload = json.loads(chunk)
            _check(
                payload.get("object") == "chat.completion.chunk",
                "stream chunk has wrong object",
            )
            for choice in payload.get("choices", []):
                content += (choice.get("delta") or {}).get("content") or ""
            if payload.get("gateway"):
                gateway = payload["gateway"]
            if payload.get("usage"):
                usage = payload["usage"]
        _check(bool(content.strip()), "stream had no assistant content")
        _check(bool(gateway), "stream had no final gateway metadata")
        return {
            "streamed": True,
            "content": content,
            "gateway": gateway,
            "usage": usage,
        }, response_headers
    response = client.post("/v1/chat/completions", headers=headers, json=body)
    _check(
        response.status_code == 200,
        f"HTTP {response.status_code}: {_error_text(response)}",
    )
    payload = response.json()
    return payload, dict(response.headers)


def _validate(payload: dict, headers: dict, case: LiveCase, budget: float) -> dict:
    _check(
        payload.get("object") == "chat.completion",
        "response is not an OpenAI chat.completion",
    )
    _check(isinstance(payload.get("id"), str) and payload["id"], "response has no id")
    choices = payload.get("choices") or []
    _check(bool(choices), "response has no choices")
    message = choices[0].get("message") or {}
    _check(message.get("role") == "assistant", "choice message role is not assistant")
    _check(bool(str(message.get("content") or "").strip()), "assistant content is empty")
    usage = payload.get("usage") or {}
    _check(int(usage.get("total_tokens") or 0) > 0, "usage.total_tokens is missing or zero")
    _check(
        int(usage.get("prompt_tokens") or 0) > 0,
        "usage.prompt_tokens is missing or zero",
    )
    _check(
        int(usage.get("completion_tokens") or 0) > 0,
        "usage.completion_tokens is missing or zero",
    )
    _check(
        int(usage.get("total_tokens") or 0)
        == int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0),
        "usage.total_tokens is not prompt_tokens + completion_tokens",
    )
    _check(bool(choices[0].get("finish_reason")), "choice finish_reason is empty")
    gateway = payload.get("gateway") or {}
    _check(
        gateway.get("provider") == case.deployment,
        f"gateway.provider={gateway.get('provider')!r}",
    )
    model = str(payload.get("model") or "")
    _check(bool(model), "response model is empty")
    _check(bool(gateway.get("served_model")), "gateway.served_model is empty")
    cost_info = gateway.get("cost") or {}
    cost_source = cost_info.get("source") or gateway.get("cost_source")
    _check(bool(cost_source), "gateway cost source is missing")
    _check(cost_source != "unavailable", "gateway could not price the commercial call")
    cost = float(
        gateway.get("billable_cost_usd") or cost_info.get("usd") or gateway.get("cost_usd") or 0.0
    )
    _check(cost > 0, "billable cost is not positive")
    _check(cost <= budget, f"cost ${cost:.6f} exceeds budget ${budget:.2f}")
    billable_tokens = gateway.get("billable_tokens")
    _check(
        int(billable_tokens or 0) == int(usage.get("total_tokens") or 0),
        "gateway.billable_tokens does not match usage",
    )
    _check(
        headers.get("x-gateway-provider") == case.deployment,
        f"X-Gateway-Provider={headers.get('x-gateway-provider')!r}",
    )
    _check(bool(headers.get("x-request-id")), "X-Request-Id header is missing")
    _check(bool(headers.get("x-gateway-cost-usd")), "X-Gateway-Cost-USD header is missing")
    _check(
        headers.get("x-gateway-cost-source") == cost_source,
        f"X-Gateway-Cost-Source={headers.get('x-gateway-cost-source')!r}",
    )
    header_cost = float(headers.get("x-gateway-cost-usd") or 0.0)
    _check(abs(header_cost - cost) < 1e-8, "X-Gateway-Cost-USD does not match the body")
    return {
        "model": model,
        "tokens": int(usage.get("total_tokens") or 0),
        "cost_usd": cost,
        "cost_source": cost_source,
        "provider": gateway.get("provider"),
    }


def _validate_stream(payload: dict, headers: dict, case: LiveCase, budget: float) -> dict:
    """Validate the final streamed chunk, where usage and gateway metadata live."""
    _check(payload.get("streamed") is True, "stream marker is missing")
    gateway = payload.get("gateway") or {}
    usage = payload.get("usage") or {}
    _check(
        gateway.get("provider") == case.deployment,
        f"gateway.provider={gateway.get('provider')!r}",
    )
    _check(bool(gateway.get("served_model")), "streamed served_model is empty")
    _check(
        int(usage.get("total_tokens") or 0) > 0,
        "streamed usage.total_tokens is missing or zero",
    )
    _check(
        int(usage.get("prompt_tokens") or 0) > 0,
        "streamed usage.prompt_tokens is missing or zero",
    )
    _check(
        int(usage.get("completion_tokens") or 0) > 0,
        "streamed usage.completion_tokens is missing or zero",
    )
    cost_info = gateway.get("cost") or {}
    cost_source = cost_info.get("source") or gateway.get("cost_source")
    _check(bool(cost_source), "streamed cost source is missing")
    _check(
        cost_source != "unavailable",
        "gateway could not price the streamed commercial call",
    )
    cost = float(gateway.get("billable_cost_usd") or cost_info.get("usd") or 0.0)
    _check(cost > 0, "streamed billable cost is not positive")
    _check(cost <= budget, f"cost ${cost:.6f} exceeds budget ${budget:.2f}")
    _check(
        headers.get("x-gateway-request-class") is not None,
        "streaming response has no request-class header",
    )
    return {
        "model": str(gateway.get("served_model") or case.model),
        "tokens": int(usage.get("total_tokens") or 0),
        "cost_usd": cost,
        "cost_source": cost_source,
        "provider": gateway.get("provider"),
    }


def _check_error_shapes(client: httpx.Client) -> None:
    unauthorized = client.post("/v1/chat/completions", json={"model": "smart-chat", "messages": []})
    _check(
        unauthorized.status_code == 401,
        f"unauthenticated request returned {unauthorized.status_code}",
    )
    body = unauthorized.json()
    _check(
        isinstance(body.get("error"), dict) and bool(body["error"].get("message")),
        "401 body is not an OpenAI-shaped error",
    )


def main() -> int:
    if os.environ.get("SHG_LIVE_PROVIDER_SMOKE") != "1":
        print("skipped: set SHG_LIVE_PROVIDER_SMOKE=1 to allow real, billable provider calls")
        return 0
    case = _select_case()
    if case is None:
        return 0
    api_key = os.environ.get("SHG_API_KEY") or os.environ.get("SHG_BOOTSTRAP_API_KEY")
    admin_key = os.environ.get("SHG_ADMIN_API_KEY") or os.environ.get("SHG_BOOTSTRAP_ADMIN_KEY")
    if not api_key or not admin_key:
        print("skipped: SHG_API_KEY/SHG_BOOTSTRAP_API_KEY and SHG_ADMIN_API_KEY are required")
        return 0
    base_url = os.environ.get("SHG_GATEWAY_URL", "http://localhost:8000").rstrip("/")
    budget = float(os.environ.get("SHG_LIVE_COST_BUDGET_USD", "0.05"))
    max_tokens = max(1, min(int(os.environ.get("SHG_LIVE_MAX_TOKENS", "16")), 64))
    try:
        worst_case = preflight_budget(budget, max_tokens)
    except SmokeFailure as exc:
        print(f"skipped: {exc}")
        return 0
    print(
        f"preflight: one request, max_tokens={max_tokens}, observed-cost cap=${budget:.2f}, "
        f"conservative worst-case=${worst_case:.6f}"
    )
    stream = os.environ.get("SHG_LIVE_STREAM") == "1"
    admin = {"X-Admin-Key": admin_key}
    class_name = ""
    previous: bool | None = None
    started = time.monotonic()
    try:
        with httpx.Client(base_url=base_url, timeout=60.0) as client:
            health = client.get("/healthz")
            _check(
                health.status_code == 200,
                f"gateway /healthz returned {health.status_code}",
            )
            validate = client.get(f"/api/admin/providers/{case.deployment}/validate", headers=admin)
            _check(
                validate.status_code == 200,
                f"provider lookup failed: {_error_text(validate)}",
            )
            previous = bool(validate.json().get("enabled"))
            _enable(client, admin, case)
            class_name = _ensure_class(client, admin, case)
            _check_error_shapes(client)
            payload, headers = _run_completion(client, api_key, class_name, max_tokens, stream)
            if stream:
                summary = _validate_stream(payload, headers, case, budget)
            else:
                summary = _validate(payload, headers, case, budget)
    except (httpx.HTTPError, SmokeFailure, ValueError) as exc:
        print(f"LIVE FAIL {case.provider}: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if class_name:
            with httpx.Client(base_url=base_url, timeout=15.0) as cleanup:
                cleanup.delete(f"/api/admin/request-classes/{class_name}", headers=admin)
        if previous is not None:
            with httpx.Client(base_url=base_url, timeout=15.0) as cleanup:
                _restore(cleanup, admin, case, previous)
    elapsed = time.monotonic() - started
    mode = "streaming" if stream else "non-streaming"
    print(f"LIVE PASS {case.provider} ({mode}) in {elapsed:.2f}s")
    print(
        "  model={model} provider={provider} tokens={tokens} cost=${cost:.6f} cost_source={cost_source}".format(
            **summary
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
