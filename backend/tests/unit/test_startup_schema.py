from __future__ import annotations

import pytest
from app import main

REQUIRED = {"providers", "requests", "provider_attempts", "feature_budgets", "budget_holds"}


class _Settings:
    environment = "production"
    database_url = "postgresql+asyncpg://gateway:secret@localhost/gateway"


class _Connection:
    def __init__(self, present: set[str]) -> None:
        self.present = present

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def scalar(self, statement: object, params: dict[str, str] | None = None) -> str | None:
        name = (params or {})["name"]
        return name if name in self.present else None


class _Engine:
    def __init__(self, present: set[str]) -> None:
        self.present = present

    def connect(self) -> _Connection:
        return _Connection(self.present)


async def test_production_startup_rejects_a_schema_missing_new_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "get_settings", lambda: _Settings())
    monkeypatch.setattr(main, "get_engine", lambda: _Engine({"providers", "requests"}))
    with pytest.raises(RuntimeError, match="missing or out of date"):
        await main._prepare_database()


async def test_production_startup_accepts_all_required_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "get_settings", lambda: _Settings())
    monkeypatch.setattr(main, "get_engine", lambda: _Engine(REQUIRED))
    await main._prepare_database()
