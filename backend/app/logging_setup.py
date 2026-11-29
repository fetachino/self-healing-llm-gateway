"""Structured JSON logging with secret and PII redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings

_SECRET_PATTERNS = [
    re.compile(r"shg_[a-z]+_[0-9a-f]{8}_[A-Za-z0-9_-]{8,}", re.IGNORECASE),
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"(?i)bearer[ ]+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(authorization|x-admin-key|api[_-]?key)[ ]*[:=][ ]*[^ ]+"),
]
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.][A-Za-z]{2,}")


def redact(value: str) -> str:
    text = _EMAIL.sub("[redacted-email]", value)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted-secret]", text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        for key in ("request_id", "tenant_id", "provider", "model", "attempt", "status"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        for key, value in getattr(record, "extra_fields", {}).items():
            payload[key] = redact(value) if isinstance(value, str) else value
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        prefix = f"{datetime.now(UTC).isoformat()} {record.levelname:<5} {record.name}: "
        base = prefix + redact(record.getMessage())
        request_id = getattr(record, "request_id", None)
        if request_id:
            base += f" request_id={request_id}"
        return base


def configure_logging() -> None:
    settings = get_settings()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if settings.log_json else TextFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level.upper())
    for noisy in ("uvicorn.access", "httpx", "httpcore", "LiteLLM", "litellm", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log_extra(**fields: Any) -> dict[str, Any]:
    """Attach structured, redacted fields to a log record."""
    return {
        "extra_fields": {
            key: redact(value) if isinstance(value, str) else value for key, value in fields.items()
        }
    }
