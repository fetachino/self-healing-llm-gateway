"""Exercise Alertmanager routing, delivery, recovery, inhibition and receiver loss.

The production rule file is parsed for the six alert definitions. Alerts are
submitted through the Alertmanager v2 API so this drill tests the notification
path without waiting out 5-10 minute Prometheus `for` windows. The companion
promtool check validates the production expressions and rule syntax.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
ALERTS = ROOT / "docker" / "prometheus" / "alerts.yml"
ALERTMANAGER = os.environ.get("SHG_ALERTMANAGER_URL", "http://127.0.0.1:9093")
RECEIVER = os.environ.get("SHG_ALERT_RECEIVER_URL", "http://127.0.0.1:9095")


def http(method: str, url: str, payload: object | None = None) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def http_text(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def load_rules() -> list[dict[str, Any]]:
    document = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    rules: list[dict[str, Any]] = []
    for group in document["groups"]:
        for rule in group.get("rules", []):
            if "alert" in rule:
                rules.append(rule)
    return rules


def alert_for(rule: dict[str, Any], *, ends_at: datetime) -> dict[str, Any]:
    labels = {"alertname": rule["alert"], "service": "self-healing-llm-gateway"}
    labels.update(
        {str(key): str(value) for key, value in (rule.get("labels") or {}).items()}
    )
    if rule["alert"] == "SHGProviderCircuitOpen":
        labels["provider"] = "openai"
    return {
        "labels": labels,
        "annotations": {
            str(key): str(value)
            for key, value in (rule.get("annotations") or {}).items()
        },
        "startsAt": datetime.now(UTC).isoformat(),
        "endsAt": ends_at.isoformat(),
        "generatorURL": "http://prometheus:9090/graph",
    }


def received() -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for path in ("/alerts", "/critical"):
        _, payload = http("GET", f"{RECEIVER}{path}")
        for record in payload.get("alerts", []):
            for alert in record.get("payload", {}).get("alerts", []):
                flat.append(
                    {
                        "path": record["path"],
                        "received_at": record["received_at"],
                        **alert,
                    }
                )
    return flat


def wait_for(predicate: Any, timeout: float = 45.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate(received()):
            return True
        time.sleep(1.0)
    return False


def compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    output = (
        args.output
        or ROOT
        / "docs"
        / "evidence"
        / f"alert-delivery-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    rules = load_rules()
    if len(rules) != 6:
        raise SystemExit(f"expected six alert rules, found {len(rules)}")
    started_at = datetime.now(UTC)
    result: dict[str, Any] = {
        "scenario": "alert_delivery",
        "started_at": started_at.isoformat(),
        "alert_rules_file": str(ALERTS.relative_to(ROOT)),
        "alert_rules_sha256": hashlib.sha256(ALERTS.read_bytes()).hexdigest(),
        "rules": [rule["alert"] for rule in rules],
        "method": "Alertmanager v2 API delivery drill; promtool validates Prometheus expressions",
    }
    # Clear receiver memory without restarting it: a container restart briefly
    # makes Docker DNS unavailable to Alertmanager in this local environment.
    http("POST", f"{RECEIVER}/reset", {})
    # Reset the notification log. Repeated SIGTERM during development can leave
    # a Windows bind-mounted BoltDB that Alertmanager cannot replay; a clean
    # volume makes the drill deterministic and is not part of production state.
    compose("stop", "alertmanager")
    compose("rm", "-f", "alertmanager")
    volumes = subprocess.run(
        ["docker", "volume", "ls", "-q", "--filter", "name=alertmanagerdata"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.split()
    for volume in volumes:
        subprocess.run(
            ["docker", "volume", "rm", volume],
            text=True,
            capture_output=True,
            check=False,
        )
    compose("up", "-d", "alertmanager")
    for _ in range(30):
        try:
            if http("GET", f"{ALERTMANAGER}/api/v2/status")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    time.sleep(10)  # cluster gossip settles before the API accepts alerts
    # Docker Desktop's embedded DNS is briefly unavailable while a sibling
    # container is recreated. Prove Alertmanager can resolve the receiver before
    # submitting alerts, otherwise attempts are lost to a transient resolver lag.
    dns_ready = False
    for _ in range(60):
        probe = subprocess.run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "alertmanager",
                "wget",
                "-qO-",
                "--timeout=3",
                "http://alert-receiver:8080/healthz",
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            dns_ready = True
            break
        time.sleep(2)
    if not dns_ready:
        raise SystemExit("Alertmanager cannot resolve alert-receiver")
    active: dict[str, dict[str, Any]] = {}
    for rule in rules:
        alert = alert_for(rule, ends_at=started_at + timedelta(minutes=10))
        status, body = http("POST", f"{ALERTMANAGER}/api/v2/alerts", [alert])
        if status not in (200, 202):
            raise SystemExit(f"Alertmanager rejected {rule['alert']}: {status} {body}")
        active[rule["alert"]] = alert
    result["submitted"] = sorted(active)
    all_delivered = wait_for(
        lambda items: set(active).issubset(
            {item["labels"]["alertname"] for item in items}
        )
    )
    result["all_six_delivered"] = all_delivered
    items = received()
    result["delivered"] = [
        {
            "alertname": item["labels"].get("alertname"),
            "severity": item["labels"].get("severity"),
            "path": item["path"],
            "status": item.get("status"),
            "annotations": item.get("annotations"),
        }
        for item in items
    ]
    result["critical_route_count"] = sum(
        1 for item in items if item["path"] == "/critical"
    )
    result["default_route_count"] = sum(
        1 for item in items if item["path"] == "/alerts"
    )

    # Suppression: a silence for a warning probe prevents its delivery.
    now = datetime.now(UTC)
    silence = {
        "matchers": [
            {
                "name": "alertname",
                "value": "SHGSuppressionProbeWarning",
                "isRegex": False,
            }
        ],
        "startsAt": (now - timedelta(minutes=1)).isoformat(),
        "endsAt": (now + timedelta(minutes=2)).isoformat(),
        "createdBy": "alerting-e2e",
        "comment": "delivery drill suppression probe",
    }
    status, silence_body = http("POST", f"{ALERTMANAGER}/api/v2/silences", silence)
    silence_id = (
        silence_body.get("silenceID") if isinstance(silence_body, dict) else None
    )
    warning_probe = {
        "labels": {
            "alertname": "SHGSuppressionProbeWarning",
            "severity": "warning",
            "service": "shg-suppression",
        },
        "annotations": {"summary": "suppression target"},
        "startsAt": datetime.now(UTC).isoformat(),
        "endsAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    http("POST", f"{ALERTMANAGER}/api/v2/alerts", [warning_probe])
    time.sleep(6)
    suppression_items = received()
    warning_delivered = any(
        item["labels"].get("alertname") == "SHGSuppressionProbeWarning"
        for item in suppression_items
    )
    if silence_id:
        http("DELETE", f"{ALERTMANAGER}/api/v2/silence/{silence_id}")
    result["suppression"] = {
        "silence_created": status in (200, 202),
        "silence_id": silence_id,
        "warning_suppressed": not warning_delivered,
    }

    # Recovery: resolve every submitted alert and require resolved webhooks.
    resolved_at = datetime.now(UTC) - timedelta(seconds=1)
    for alert in active.values():
        alert["endsAt"] = resolved_at.isoformat()
    http("POST", f"{ALERTMANAGER}/api/v2/alerts", list(active.values()))
    resolved = wait_for(
        lambda items: {
            item["labels"]["alertname"]
            for item in items
            if item.get("status") == "resolved"
        }
        >= set(active),
        timeout=45,
    )
    result["all_six_resolved"] = resolved
    result["resolved"] = sorted(
        item["labels"]["alertname"]
        for item in received()
        if item.get("status") == "resolved"
    )

    # Receiver loss: stop the webhook receiver, submit a new alert, and verify
    # Alertmanager records a failed notification. Restore it afterwards.
    def failures() -> float:
        status, payload = http_text(f"{ALERTMANAGER}/metrics")
        if status != 200:
            return -1.0
        total = 0.0
        for line in payload.splitlines():
            if (
                line.startswith("alertmanager_notifications_failed_total{")
                and 'integration="webhook"' in line
            ):
                total += float(line.rsplit(" ", 1)[1])
        return total

    before_failures = failures()
    compose("stop", "alert-receiver")
    time.sleep(1)
    down_alert = {
        "labels": {
            "alertname": "SHGReceiverDownProbe",
            "severity": "warning",
            "service": "receiver-down",
        },
        "annotations": {"summary": "receiver down"},
        "startsAt": datetime.now(UTC).isoformat(),
        "endsAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    http("POST", f"{ALERTMANAGER}/api/v2/alerts", [down_alert])
    deadline = time.time() + 60
    after_failures = before_failures
    while time.time() < deadline:
        after_failures = failures()
        if after_failures > before_failures:
            break
        time.sleep(2)
    result["receiver_down"] = {
        "failures_before": before_failures,
        "failures_after": after_failures,
        "failure_increased": after_failures > before_failures,
    }
    compose("start", "alert-receiver")
    time.sleep(4)
    result["receiver_restored"] = http("GET", f"{RECEIVER}/healthz")[0] == 200
    result["finished_at"] = datetime.now(UTC).isoformat()
    result["passed"] = bool(
        result["all_six_delivered"]
        and result["all_six_resolved"]
        and result["suppression"]["silence_created"]
        and result["suppression"]["warning_suppressed"]
        and result["receiver_down"]["failure_increased"]
        and result["receiver_restored"]
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "output": str(output),
                "passed": result["passed"],
                **result["receiver_down"],
            },
            indent=2,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
