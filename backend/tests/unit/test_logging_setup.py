from __future__ import annotations

from app.logging_setup import redact


def test_redacts_urlsafe_gateway_api_keys() -> None:
    key = "shg_live_7e570001_demo-secret_9f2c41"
    assert key not in redact(f"Authorization: Bearer {key}")
    assert "[redacted-secret]" in redact(key)


def test_redacts_key_in_structured_message() -> None:
    assert redact("bootstrap shg_live_7e570001_test-secret-0123456789 failed") == (
        "bootstrap [redacted-secret] failed"
    )


def test_redacts_email_addresses() -> None:
    assert redact("contact ops@example.com") == "contact [redacted-email]"
