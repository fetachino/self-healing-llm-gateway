from __future__ import annotations

from app.config import Settings


def test_empty_metrics_token_is_treated_as_unset() -> None:
    settings = Settings(metrics_token="")
    assert settings.metrics_token is None


def test_metrics_token_is_preserved() -> None:
    settings = Settings(metrics_token="secret")
    assert settings.metrics_token is not None
    assert settings.metrics_token.get_secret_value() == "secret"
