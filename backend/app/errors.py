"""Typed gateway errors and provider error normalization."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorClass(StrEnum):
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    SERVER_ERROR = "server_error"
    UNAVAILABLE = "unavailable"
    CONNECTION = "connection"
    AUTH = "auth"
    BAD_REQUEST = "bad_request"
    CONTEXT_LENGTH = "context_length"
    CONTENT_POLICY = "content_policy"
    CANCELLED = "cancelled"
    INTERNAL = "internal"
    UNKNOWN = "unknown"


TERMINAL_CLASSES: frozenset[ErrorClass] = frozenset(
    {ErrorClass.BAD_REQUEST, ErrorClass.CONTEXT_LENGTH, ErrorClass.CONTENT_POLICY}
)

RETRYABLE_CLASSES: frozenset[ErrorClass] = frozenset(
    {
        ErrorClass.TIMEOUT,
        ErrorClass.RATE_LIMIT,
        ErrorClass.SERVER_ERROR,
        ErrorClass.UNAVAILABLE,
        ErrorClass.CONNECTION,
    }
)


class GatewayError(Exception):
    """An error that maps onto an OpenAI-compatible error envelope."""

    def __init__(
        self,
        message: str,
        *args: object,
        code: str = "gateway_error",
        status_code: int = 500,
        error_class: ErrorClass = ErrorClass.INTERNAL,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.error_class = error_class
        self.retryable = retryable
        self.details = details or {}

    def to_envelope(self, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": {
                "message": self.message,
                "type": self.code,
                "code": self.code,
                "class": str(self.error_class),
                "retryable": self.retryable,
            }
        }
        if request_id:
            payload["error"]["request_id"] = request_id
        if self.details:
            payload["error"]["details"] = self.details
        return payload


class AuthenticationError(GatewayError):
    def __init__(self, message: str = "Invalid or missing API key") -> None:
        super().__init__(message, code="invalid_api_key", status_code=401, error_class=ErrorClass.AUTH)


class AuthorizationError(GatewayError):
    def __init__(self, message: str = "Not permitted") -> None:
        super().__init__(message, code="forbidden", status_code=403, error_class=ErrorClass.AUTH)


class NotFoundError(GatewayError):
    def __init__(self, message: str = "Resource not found") -> None:
        super().__init__(message, code="not_found", status_code=404, error_class=ErrorClass.BAD_REQUEST)


class InvalidRequestError(GatewayError):
    def __init__(self, message: str, code: str = "invalid_request") -> None:
        super().__init__(message, code=code, status_code=400, error_class=ErrorClass.BAD_REQUEST)


class RateLimitExceeded(GatewayError):
    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(
            message,
            code="rate_limit_exceeded",
            status_code=429,
            error_class=ErrorClass.RATE_LIMIT,
            retryable=True,
            details={"retry_after_seconds": retry_after},
        )
        self.retry_after = retry_after


class BudgetExceeded(GatewayError):
    def __init__(
        self,
        message: str,
        scope: str,
        limit_usd: float,
        spent_usd: float,
        reserved_usd: float = 0.0,
        feature: str | None = None,
    ) -> None:
        details = {
            "scope": scope,
            "limit_usd": limit_usd,
            "spent_usd": round(spent_usd, 6),
            "reserved_usd": round(reserved_usd, 6),
        }
        if feature is not None:
            details["feature"] = feature
        super().__init__(
            message,
            code="budget_exceeded",
            status_code=402,
            error_class=ErrorClass.BAD_REQUEST,
            details=details,
        )


class PayloadTooLarge(GatewayError):
    def __init__(self, limit: int) -> None:
        super().__init__(
            f"Request body exceeds the {limit} byte limit",
            code="payload_too_large",
            status_code=413,
            error_class=ErrorClass.BAD_REQUEST,
        )


class ProviderUnavailable(GatewayError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="all_providers_unavailable",
            status_code=503,
            error_class=ErrorClass.UNAVAILABLE,
            retryable=True,
            details=details,
        )


class NoRouteForModel(GatewayError):
    def __init__(self, model: str, available: list[str]) -> None:
        super().__init__(
            f"No enabled provider serves model {model!r}",
            code="model_not_found",
            status_code=404,
            error_class=ErrorClass.BAD_REQUEST,
            details={"requested_model": model, "available_models": available},
        )


class NoCompatibleProvider(GatewayError):
    def __init__(self, model: str, *, requires_tools: bool, requires_streaming: bool) -> None:
        requirements = []
        if requires_tools:
            requirements.append("tool calling")
        if requires_streaming:
            requirements.append("streaming")
        super().__init__(
            f"No enabled provider serves model {model!r} with {' and '.join(requirements)} support",
            code="provider_capability_mismatch",
            status_code=400,
            error_class=ErrorClass.BAD_REQUEST,
            details={
                "requested_model": model,
                "requires_tools": requires_tools,
                "requires_streaming": requires_streaming,
            },
        )


class QueueFull(GatewayError):
    def __init__(self, depth: int, maximum: int) -> None:
        super().__init__(
            "Deferred queue is at capacity",
            code="queue_full",
            status_code=429,
            error_class=ErrorClass.RATE_LIMIT,
            retryable=True,
            details={"depth": depth, "max_depth": maximum},
        )


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Return the exception and its implicit/explicit causes, without cycles."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return chain


def _has_connection_signal(exc: BaseException) -> bool:
    """Detect transport failures even when an SDK wraps them in a 500 error."""
    for item in _exception_chain(exc):
        name = type(item).__name__.lower()
        text = str(item).lower()
        if any(
            marker in name
            for marker in ("apiconnection", "connecterror", "connectionerror", "connectionrefused")
        ):
            return True
        if any(
            marker in text
            for marker in (
                "connection refused",
                "connection reset",
                "failed to establish a new connection",
                "connection error",
            )
        ):
            return True
    return False


def classify_exception(exc: BaseException) -> tuple[ErrorClass, bool, int]:
    """Normalize provider exceptions into (class, retryable, http_status)."""
    name = type(exc).__name__.lower()
    text = str(exc).lower()

    # LiteLLM can wrap a refused connection in an APIError with status 500.
    # The transport cause is more specific than the wrapper's status.
    if _has_connection_signal(exc):
        return ErrorClass.CONNECTION, True, 502

    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        code = getattr(exc, "code", None)
        status = code if isinstance(code, int) else None

    if isinstance(status, int):
        return classify_status(status, text)

    if "timeout" in name or "timedout" in name or "timeout" in text:
        return ErrorClass.TIMEOUT, True, 504
    if "ratelimit" in name or "rate limit" in text or "429" in text:
        return ErrorClass.RATE_LIMIT, True, 429
    if "authentication" in name or "permission" in name or "unauthorized" in text:
        return ErrorClass.AUTH, False, 502
    if "apiconnection" in name or "connect" in name:
        return ErrorClass.CONNECTION, True, 502
    if "contextwindow" in name or "context length" in text or "maximum context" in text:
        return ErrorClass.CONTEXT_LENGTH, False, 400
    if "contentpolicy" in name or "content policy" in text or "content_filter" in text:
        return ErrorClass.CONTENT_POLICY, False, 400
    if "badrequest" in name or "invalidrequest" in name or "unprocessable" in name:
        return ErrorClass.BAD_REQUEST, False, 400
    if "serviceunavailable" in name or "unavailable" in text or "503" in text:
        return ErrorClass.UNAVAILABLE, True, 503
    if "internalserver" in name or "servererror" in name or "500" in text:
        return ErrorClass.SERVER_ERROR, True, 502
    return ErrorClass.UNKNOWN, False, 502


def classify_status(status: int, text: str = "") -> tuple[ErrorClass, bool, int]:
    if status == 408:
        return ErrorClass.TIMEOUT, True, 504
    if status == 429:
        return ErrorClass.RATE_LIMIT, True, 429
    if status in (401, 403):
        return ErrorClass.AUTH, False, 502
    if status == 404:
        return ErrorClass.BAD_REQUEST, False, 404
    if status == 413 or "context" in text:
        return ErrorClass.CONTEXT_LENGTH, False, 400
    if status in (400, 422):
        return ErrorClass.BAD_REQUEST, False, 400
    if status in (502, 504):
        return ErrorClass.UNAVAILABLE, True, 502
    if status == 503:
        return ErrorClass.UNAVAILABLE, True, 503
    if status >= 500:
        return ErrorClass.SERVER_ERROR, True, 502
    return ErrorClass.UNKNOWN, False, 502
