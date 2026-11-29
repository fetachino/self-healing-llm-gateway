"""Provider adapter contract shared by the mock family and LiteLLM-backed deployments."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class Deployment:
    """A routable provider deployment, resolved from configuration."""

    id: str
    name: str
    kind: str
    public_model: str
    model: str
    litellm_model: str | None
    api_base: str | None
    api_key_env: str | None
    priority: int
    weight: float
    timeout_seconds: float | None
    input_price_per_mtok: float
    output_price_per_mtok: float
    context_window: int
    supports_streaming: bool
    supports_tools: bool
    base_latency_ms: int = 0
    health_window_seconds: float | None = None
    breaker_error_rate_threshold: float | None = None
    breaker_p95_latency_ms: float | None = None
    breaker_min_observations: int | None = None
    breaker_cooldown_seconds: float | None = None

    @property
    def provider_family(self) -> str:
        """The upstream dialect; mock deployments are not LiteLLM providers."""
        if self.kind == "mock":
            return "mock"
        model = self.litellm_model or self.model
        return model.split("/", 1)[0] if "/" in model else self.kind

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "public_model": self.public_model,
            "model": self.model,
            "litellm_model": self.litellm_model,
            "api_base": self.api_base,
            "api_key_env": self.api_key_env,
            "priority": self.priority,
            "weight": self.weight,
            "timeout_seconds": self.timeout_seconds,
            "input_price_per_mtok": self.input_price_per_mtok,
            "output_price_per_mtok": self.output_price_per_mtok,
            "context_window": self.context_window,
            "supports_streaming": self.supports_streaming,
            "supports_tools": self.supports_tools,
            "base_latency_ms": self.base_latency_ms,
            "provider_family": self.provider_family,
            "health_window_seconds": self.health_window_seconds,
            "breaker_error_rate_threshold": self.breaker_error_rate_threshold,
            "breaker_p95_latency_ms": self.breaker_p95_latency_ms,
            "breaker_min_observations": self.breaker_min_observations,
            "breaker_cooldown_seconds": self.breaker_cooldown_seconds,
        }

    @classmethod
    def from_row(cls, row: Any) -> Deployment:
        return cls(
            id=row.id,
            name=row.name,
            kind=row.kind,
            public_model=row.public_model,
            model=row.model,
            litellm_model=row.litellm_model,
            api_base=row.api_base,
            api_key_env=row.api_key_env,
            priority=row.priority,
            weight=row.weight,
            timeout_seconds=row.timeout_seconds,
            input_price_per_mtok=row.input_price_per_mtok,
            output_price_per_mtok=row.output_price_per_mtok,
            context_window=row.context_window,
            supports_streaming=row.supports_streaming,
            supports_tools=row.supports_tools,
            base_latency_ms=row.base_latency_ms,
            health_window_seconds=getattr(row, "health_window_seconds", None),
            breaker_error_rate_threshold=getattr(row, "breaker_error_rate_threshold", None),
            breaker_p95_latency_ms=getattr(row, "breaker_p95_latency_ms", None),
            breaker_min_observations=getattr(row, "breaker_min_observations", None),
            breaker_cooldown_seconds=getattr(row, "breaker_cooldown_seconds", None),
        )


@dataclass(slots=True)
class ProviderRequest:
    messages: list[dict[str, Any]]
    model: str
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stop: list[str] | str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    seed: int | None = None
    logit_bias: dict[str, float] | None = None
    user: str | None = None
    timeout_seconds: float = 30.0
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = True
    provider_cost_usd: float | None = None
    cached_input_tokens: int = 0


@dataclass(slots=True)
class CompletionResult:
    content: str
    model: str
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[dict[str, Any]] | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class StreamChunk:
    text: str = ""
    finish_reason: str | None = None
    usage: Usage | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ProviderAdapter(Protocol):
    """Every adapter must implement both a buffered and a streaming call."""

    kind: str

    async def complete(self, deployment: Deployment, request: ProviderRequest) -> CompletionResult: ...

    def stream(self, deployment: Deployment, request: ProviderRequest) -> AsyncIterator[StreamChunk]: ...


def estimate_tokens(text: str) -> int:
    """Cheap token estimate used only when a provider omits usage data."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def prompt_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
    return "\n".join(parts)
