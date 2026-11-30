"""OpenAI-compatible request/response schemas plus gateway extensions."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _require_content_for_user(self) -> ChatMessage:
        if self.role in ("system", "user") and self.content in (None, ""):
            raise ValueError("system and user messages require content")
        return self


class ChatCompletionRequest(BaseModel):
    """Public request contract. Unknown fields are rejected rather than silently dropped."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(default="smart-chat", min_length=1, max_length=120)
    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0)
    n: int | None = Field(default=1, ge=1, le=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    stop: str | list[str] | None = None
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    logit_bias: dict[str, float] | None = None
    user: str | None = Field(default=None, max_length=200)
    tools: list[dict[str, Any]] | None = Field(default=None, max_length=32)
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    seed: int | None = None

    # Gateway extensions, namespaced to avoid clashing with provider parameters.
    deferred: bool = False
    cache: bool | None = None
    idempotency_key: str | None = Field(default=None, max_length=120)
    # Attribution dimensions. Both are validated again against server-owned
    # configuration before routing; arbitrary provider names are never accepted.
    feature: str = Field(default="default", min_length=1, max_length=80)
    request_class: str = Field(default="default", min_length=1, max_length=40)

    @field_validator("feature", "request_class")
    @classmethod
    def _validate_attribution_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not all(character.isalnum() or character in "._:-" for character in cleaned):
            raise ValueError(
                "feature and request_class accept letters, digits, dot, underscore, colon and hyphen"
            )
        return cleaned

    @field_validator("stop")
    @classmethod
    def _validate_stop(cls, value: str | list[str] | None) -> str | list[str] | None:
        if isinstance(value, list) and (len(value) > 4 or any(not item or len(item) > 64 for item in value)):
            raise ValueError("stop accepts up to 4 non-empty sequences of at most 64 characters")
        if isinstance(value, str) and len(value) > 64:
            raise ValueError("stop sequences must be at most 64 characters")
        return value

    @model_validator(mode="after")
    def _validate_stream_replay(self) -> ChatCompletionRequest:
        if self.stream and self.idempotency_key:
            raise ValueError("idempotency_key is not supported for streaming requests")
        if self.stream and self.deferred:
            raise ValueError("deferred requests cannot be streamed")
        if self.deferred and self.tools:
            raise ValueError("deferred requests may not call tools")
        return self

    def cache_key_payload(self) -> dict[str, Any]:
        """Stable subset of the request that determines the completion."""
        return {
            "model": self.model,
            "messages": [message.model_dump(exclude_none=True) for message in self.messages],
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": self.max_tokens,
            "stop": self.stop,
            "tools": self.tools,
            "tool_choice": self.tool_choice,
            "response_format": self.response_format,
            "seed": self.seed,
            "presence_penalty": self.presence_penalty,
            "frequency_penalty": self.frequency_penalty,
            "logit_bias": self.logit_bias,
        }


class UsageOut(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChoiceOut(BaseModel):
    index: int = 0
    message: dict[str, Any]
    finish_reason: str | None = None


class CostOut(BaseModel):
    usd: float
    source: Literal["provider_reported", "gateway_estimate", "unavailable"]
    note: str = "Estimated cost, not a provider invoice."


class HedgeMetadata(BaseModel):
    provider: str
    outcome: str
    latency_ms: float
    usage: UsageOut
    cost: CostOut


class GatewayMetadata(BaseModel):
    request_id: str
    provider: str
    served_model: str
    attempts: int
    failovers: int
    latency_ms: float
    cache_hit: bool = False
    deferred: bool = False
    cost: CostOut
    routing_outcome: str
    feature: str = "default"
    request_class: str = "default"
    routing_reason: str | None = None
    hedge: HedgeMetadata | None = None
    billable_cost_usd: float = 0.0
    billable_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChoiceOut]
    usage: UsageOut
    system_fingerprint: str | None = None
    gateway: GatewayMetadata


class DeferredAccepted(BaseModel):
    id: str
    object: Literal["gateway.deferred_request"] = "gateway.deferred_request"
    status: str
    created_at: str
    poll_url: str
    attempts: int
    max_attempts: int


class ModelCard(BaseModel):
    id: str
    object: Literal["model"] = "model"
    owned_by: str
    providers: list[str]
    context_window: int


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard]


class ProviderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    kind: Literal["mock", "litellm"] = "litellm"
    public_model: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=1, max_length=160)
    litellm_model: str | None = Field(default=None, max_length=160)
    api_base: str | None = Field(default=None, max_length=300)
    api_key_env: str | None = Field(default=None, max_length=120)
    priority: int = Field(default=100, ge=0, le=10000)
    weight: float = Field(default=1.0, gt=0, le=1000)
    enabled: bool = False
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)
    input_price_per_mtok: float = Field(default=0.0, ge=0)
    output_price_per_mtok: float = Field(default=0.0, ge=0)
    context_window: int = Field(default=32768, gt=0)
    supports_streaming: bool = True
    supports_tools: bool = False
    base_latency_ms: int = Field(default=40, ge=0)


class ProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=10000)
    weight: float | None = Field(default=None, gt=0, le=1000)
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class RequestClassPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=80)
    priority: int | None = Field(default=None, ge=0, le=10000)
    weight: float | None = Field(default=None, gt=0, le=1000)


class RequestClassUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(default="", max_length=240)
    preferences: list[RequestClassPreference] = Field(default_factory=list, max_length=20)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    enabled: bool = True
    hedge_enabled: bool = False
    hedge_delay_ms: int = Field(default=250, ge=10, le=10000)


class TenantCreate(BaseModel):
    """Operator tenant provisioning request.

    A tenant is an isolation and billing boundary. API keys are issued
    separately so that a tenant can rotate credentials without changing its
    budget or routing configuration.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._:@-]{0,119}$")
    rate_limit_rpm: int | None = Field(default=None, ge=1, le=100000)
    daily_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
    monthly_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
    cache_enabled: bool = True


class TenantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_active: bool | None = None
    rate_limit_rpm: int | None = Field(default=None, ge=1, le=100000)
    daily_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
    monthly_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
    cache_enabled: bool | None = None


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", min_length=1, max_length=120)


class FeatureBudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
    monthly_budget_usd: float | None = Field(default=None, ge=0, le=1000000)
