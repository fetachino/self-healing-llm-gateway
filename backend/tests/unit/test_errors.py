from __future__ import annotations

from app.errors import (
    AuthenticationError,
    ErrorClass,
    GatewayError,
    InvalidRequestError,
    RateLimitExceeded,
    classify_exception,
    classify_status,
)


def test_envelope_shape_and_request_id() -> None:
    error = AuthenticationError("missing key")
    envelope = error.to_envelope("req-123")
    assert envelope["error"]["class"] == "auth"
    assert envelope["error"]["retryable"] is False
    assert envelope["error"]["request_id"] == "req-123"
    assert error.status_code == 401


def test_rate_limit_retry_after() -> None:
    error = RateLimitExceeded("slow down", retry_after=7)
    assert error.retry_after == 7
    assert error.status_code == 429


def test_status_classification() -> None:
    assert classify_status(429) == (ErrorClass.RATE_LIMIT, True, 429)
    assert classify_status(400) == (ErrorClass.BAD_REQUEST, False, 400)
    assert classify_status(503)[0] == ErrorClass.UNAVAILABLE
    assert classify_status(401)[0] == ErrorClass.AUTH
    assert classify_status(404)[0] == ErrorClass.BAD_REQUEST
    assert classify_status(418)[0] == ErrorClass.UNKNOWN


def test_exception_classification() -> None:
    assert classify_exception(TimeoutError())[0] == ErrorClass.TIMEOUT
    assert classify_exception(ConnectionError())[0] == ErrorClass.CONNECTION
    assert classify_exception(ValueError())[0] == ErrorClass.UNKNOWN
    assert classify_exception(RuntimeError())[0] == ErrorClass.UNKNOWN


def test_classification_follows_wrapped_transport_cause() -> None:
    class WrappedProviderError(Exception):
        status_code = 500

    try:
        try:
            raise ConnectionRefusedError("connection refused")
        except ConnectionRefusedError as cause:
            raise WrappedProviderError("provider failed") from cause
    except WrappedProviderError as wrapped:
        error_class, retryable, status = classify_exception(wrapped)
        assert (error_class, retryable, status) == (ErrorClass.CONNECTION, True, 502)


def test_connection_exception_name_beats_wrapper_status() -> None:
    class APIConnectionError(Exception):
        status_code = 500

    assert classify_exception(APIConnectionError("provider failed")) == (
        ErrorClass.CONNECTION,
        True,
        502,
    )


def test_gateway_error_defaults() -> None:
    error = GatewayError("boom")
    assert error.status_code == 500
    assert error.error_class == ErrorClass.INTERNAL
    assert GatewayError("nope", error_class=ErrorClass.CONTENT_POLICY).retryable is False
    assert InvalidRequestError("bad").retryable is False
