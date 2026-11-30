"""Exercise Alertmanager repeat delivery and silence expiry with a temporary config.

This is a direct Alertmanager API drill, not a Prometheus rule-lifecycle proof.
The repeat interval is reduced to 15 s for the duration of the drill, then the
original file is restored and the running config is checked against it. A
short-lived silence is used to prove suppression before expiry and delivery
after expiry.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "docker" / "alertmanager" / "alertmanager.yml"
BACKUP = ROOT / "artifacts" / "alertmanager.yml.repeat-probe.bak"
ALERTMANAGER = "http://127.0.0.1:9093"
RECEIVER = "http://127.0.0.1:9095"
PROBE = "SHGSuppressionExpiryProbe"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _post(path: str, payload: Any) -> tuple[int, Any]:
    response = httpx.post(ALERTMANAGER + path, json=payload, timeout=20.0)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


def _alerts() -> list[dict[str, Any]]:
    response = httpx.get(RECEIVER + "/alerts", timeout=20.0)
    response.raise_for_status()
    return list(response.json().get("alerts", []))


def _matching(records: list[dict[str, Any]], status: str) -> list[dict[str, Any]]:
    found = []
    for record in records:
        payload = record.get("payload", {})
        if payload.get("status") != status:
            continue
        for alert in payload.get("alerts", []):
            if alert.get("labels", {}).get("alertname") == PROBE:
                found.append(record)
                break
    return found


def _reload() -> None:
    subprocess.run(
        ["docker", "compose", "exec", "-T", "alertmanager", "kill", "-HUP", "1"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def _running_repeat() -> str:
    status = httpx.get(ALERTMANAGER + "/api/v2/status", timeout=20.0)
    status.raise_for_status()
    return str(status.json().get("config", {}).get("original", ""))


def main() -> int:
    result: dict[str, Any] = {
        "scenario": "alertmanager_repeat_and_silence_expiry",
        "method": "direct Alertmanager v2 API with a temporary 15s repeat interval",
        "direct_alertmanager_api_post": True,
        "started_at": _iso(datetime.now(UTC)),
    }
    original = CONFIG.read_text(encoding="utf-8")
    BACKUP.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(CONFIG, BACKUP)
    temporary = original.replace("repeat_interval: 1h", "repeat_interval: 15s")
    if temporary == original:
        raise SystemExit("repeat_interval: 1h not found in alertmanager.yml")
    silence_id: str | None = None
    try:
        CONFIG.write_text(temporary, encoding="utf-8")
        _reload()
        time.sleep(2.0)
        result["temporary_repeat_15s"] = "repeat_interval: 15s" in _running_repeat()
        httpx.post(RECEIVER + "/reset", json={}, timeout=20.0).raise_for_status()
        now = datetime.now(UTC)
        silence = {
            "matchers": [
                {"name": "alertname", "value": PROBE, "isRegex": False, "isEqual": True}
            ],
            "startsAt": _iso(now - timedelta(seconds=1)),
            "endsAt": _iso(now + timedelta(seconds=5)),
            "createdBy": "repeat-probe",
            "comment": "short silence expiry drill",
        }
        status, body = _post("/api/v2/silences", silence)
        silence_id = body.get("silenceID") if isinstance(body, dict) else None
        result["silence_created"] = status in (200, 202) and bool(silence_id)
        alert = {
            "labels": {
                "alertname": PROBE,
                "service": "self-healing-llm-gateway",
                "severity": "warning",
                "instance": "repeat-probe",
            },
            "annotations": {"summary": "repeat and silence expiry probe"},
            "startsAt": _iso(now - timedelta(seconds=1)),
            "endsAt": _iso(now + timedelta(seconds=90)),
        }
        status, _ = _post("/api/v2/alerts", [alert])
        result["alert_posted"] = status in (200, 202)
        time.sleep(5.0)
        during = _matching(_alerts(), "firing")
        result["suppressed_before_expiry"] = len(during) == 0
        deadline = time.monotonic() + 40.0
        after: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            after = _matching(_alerts(), "firing")
            if after:
                break
            time.sleep(2.0)
        result["delivered_after_expiry"] = bool(after)
        result["delivered_after_expiry_count"] = len(after)
        # The first post-expiry delivery proves routing. Wait past one reduced
        # repeat interval so a second webhook call proves repeat delivery too.
        time.sleep(20.0)
        repeated = _matching(_alerts(), "firing")
        result["repeat_delivery_count"] = len(repeated)
        result["repeat_observed"] = len(repeated) > len(after)
        result["delivery_times"] = [record.get("received_at") for record in repeated]
        resolve = dict(alert)
        resolve["endsAt"] = _iso(datetime.now(UTC) - timedelta(seconds=1))
        _post("/api/v2/alerts", [resolve])
        time.sleep(3.0)
        result["resolved_delivered"] = bool(_matching(_alerts(), "resolved"))
    finally:
        if silence_id:
            httpx.delete(ALERTMANAGER + "/api/v2/silence/" + silence_id, timeout=20.0)
        CONFIG.write_text(original, encoding="utf-8")
        _reload()
        time.sleep(2.0)
        restored = CONFIG.read_text(encoding="utf-8")
        result["config_restored"] = restored == original
        result["repeat_interval_restored"] = "repeat_interval: 1h" in _running_repeat()
        result["finished_at"] = _iso(datetime.now(UTC))
        result["passed"] = bool(
            result.get("temporary_repeat_15s")
            and result.get("silence_created")
            and result.get("alert_posted")
            and result.get("suppressed_before_expiry")
            and result.get("delivered_after_expiry")
            and result.get("repeat_observed")
            and result.get("resolved_delivered")
            and result.get("config_restored")
            and result.get("repeat_interval_restored")
        )
        output = (
            ROOT
            / "docs"
            / "evidence"
            / (
                "alert-repeat-silence-"
                + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                + ".json"
            )
        )
        output.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps({"output": str(output), "passed": result["passed"]}, indent=2))
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
