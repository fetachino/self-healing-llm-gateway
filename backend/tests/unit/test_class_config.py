"""Production request-class file parsing and validation."""

from __future__ import annotations

import json

import pytest
from app.routing.class_config import RequestClassConfigError, load_class_file, parse_class_specs


def _document(classes: list[dict], *, replace: bool = False) -> dict:
    return {"replace": replace, "classes": classes}


def test_valid_document_normalizes_hedging_and_preferences(tmp_path) -> None:
    path = tmp_path / "classes.json"
    path.write_text(
        json.dumps(
            _document(
                [
                    {
                        "name": "realtime",
                        "description": "latency sensitive",
                        "max_attempts": 2,
                        "preferences": [{"provider": "fast", "priority": 1}],
                        "hedging": {"enabled": True, "delay_ms": 40},
                    }
                ]
            )
        ),
        encoding="utf-8",
    )
    replace, specs = load_class_file(path)
    assert replace is False
    assert specs[0]["hedge_enabled"] is True
    assert specs[0]["hedge_delay_ms"] == 40
    assert specs[0]["preferences"] == [{"provider": "fast", "priority": 1, "weight": None}]


@pytest.mark.parametrize(
    "classes,message",
    [
        ([{"name": "Bad Name"}], "name"),
        ([{"name": "one"}, {"name": "one"}], "more than once"),
        ([{"name": "one", "max_attempts": 0}], "max_attempts"),
        ([{"name": "one", "hedging": {"enabled": True, "delay_ms": 5}}], "delay_ms"),
        ([{"name": "one", "hedging": {"enabled": "yes"}}], "enabled"),
        ([{"name": "one", "unknown": 1}], "unknown keys"),
        ([{"name": "one", "preferences": [{"provider": "x"}, {"provider": "x"}]}], "more than once"),
    ],
)
def test_invalid_class_documents_are_rejected(classes: list[dict], message: str) -> None:
    with pytest.raises(RequestClassConfigError, match=message):
        parse_class_specs(_document(classes))


def test_document_requires_classes_array() -> None:
    with pytest.raises(RequestClassConfigError, match="classes array"):
        parse_class_specs({"replace": True})


def test_file_reports_json_error(tmp_path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RequestClassConfigError, match="not valid JSON"):
        load_class_file(path)
