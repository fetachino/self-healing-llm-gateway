"""Exercise a real Prometheus rule lifecycle through Alertmanager to the receiver.

Unlike alerting_e2e.py, this drill never posts an alert to the Alertmanager API.
It drives an actual gateway condition (an open circuit breaker), waits for the
production rule to go pending and then firing after its configured for: window,
observes the webhook delivery, clears the condition, and requires the rule to
become inactive and Alertmanager to send a resolved notification.

Preconditions: the observability profile is running and the gateway breaker
cooldown is longer than the rule for: window (the default 10s cooldown is too
short for the 1m SHGProviderCircuitOpen rule). Set
SHG_BREAKER_COOLDOWN_SECONDS=600 for the drill and restore it afterwards.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
ALERTS = ROOT / "docker" / "prometheus" / "alerts.yml"
PROMETHEUS = os.environ.get("SHG_PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/")
RECEIVER = os.environ.get("SHG_ALERT_RECEIVER_URL", "http://127.0.0.1:9095").rstrip("/")
GATEWAY = os.environ.get("SHG_GATEWAY_URL", "http://127.0.0.1:8000").rstrip("/")
RULE_NAME = "SHGProviderCircuitOpen"


def _request(
    method: str,
    url: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
            return response.status, json.loads(body or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _prom_query(expression: str) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"query": expression})
    status, payload = _request("GET", f"{PROMETHEUS}/api/v1/query?{query}")
    if status != 200 or payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {status} {payload}")
    return payload["data"]["result"]


def _admin_breaker_state(provider: str, headers: dict[str, str]) -> str:
    status, payload = _request("GET", f"{GATEWAY}/api/admin/breakers", headers=headers)
    if status != 200:
        raise RuntimeError(f"breaker listing returned {status}")
    return str(payload.get("breakers", {}).get(provider, {}).get("state", "unknown"))


def _breaker_state(provider: str) -> float:
    result = _prom_query('shg_circuit_breaker_state{provider="' + provider + '"}')
    if not result:
        return 0.0
    return float(result[0]["value"][1])


def _rule() -> dict[str, Any]:
    status, payload = _request("GET", f"{PROMETHEUS}/api/v1/rules")
    if status != 200:
        raise RuntimeError(f"Prometheus rules API returned {status}")
    for group in payload["data"]["groups"]:
        for rule in group["rules"]:
            if rule.get("name") == RULE_NAME:
                return rule
    raise RuntimeError(f"rule {RULE_NAME} is not loaded by Prometheus")


def _receiver_alerts() -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for path in ("/alerts", "/critical"):
        status, payload = _request("GET", f"{RECEIVER}{path}")
        if status != 200:
            continue
        for record in payload.get("alerts", []):
            for alert in record.get("payload", {}).get("alerts", []):
                flat.append(
                    {
                        "path": record.get("path"),
                        "received_at": record.get("received_at"),
                        **alert,
                    }
                )
    return flat


def _wait(predicate: Any, timeout: float, interval: float = 1.0) -> tuple[bool, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if predicate():
            return True, time.monotonic() - started
        time.sleep(interval)
    return False, time.monotonic() - started


def _for_seconds() -> float:
    document = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    for group in document["groups"]:
        for rule in group.get("rules", []):
            if rule.get("alert") == RULE_NAME:
                raw = str(rule.get("for", "0m"))
                if raw.endswith("m"):
                    return float(raw[:-1]) * 60
                if raw.endswith("s"):
                    return float(raw[:-1])
                return float(raw)
    raise RuntimeError(f"{RULE_NAME} is missing from {ALERTS}")


def _iso() -> str:
    return datetime.now(UTC).isoformat()


def _alert_matches(alert: dict[str, Any], provider: str, status: str) -> bool:
    labels = alert.get("labels", {})
    return (
        labels.get("alertname") == RULE_NAME
        and labels.get("provider") == provider
        and alert.get("status") == status
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="mock-primary")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args()
    output = args.output or ROOT / "docs" / "evidence" / (
        "alert-lifecycle-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json"
    )
    admin_key = os.environ.get("SHG_ADMIN_API_KEY", "")
    chaos_key = os.environ.get("SHG_CHAOS_API_KEY", "")
    api_key = os.environ.get("SHG_API_KEY") or os.environ.get(
        "SHG_BOOTSTRAP_API_KEY", ""
    )
    if not admin_key or not chaos_key or not api_key:
        raise SystemExit(
            "SHG_ADMIN_API_KEY, SHG_CHAOS_API_KEY and SHG_API_KEY/SHG_BOOTSTRAP_API_KEY are required"
        )
    admin = {"X-Admin-Key": admin_key}
    chaos = {"X-Chaos-Key": chaos_key}
    auth = {"X-API-Key": api_key}
    for_seconds = _for_seconds()
    started = _iso()
    result: dict[str, Any] = {
        "scenario": "prometheus_rule_lifecycle",
        "method": "real gateway condition -> Prometheus rule evaluation -> Alertmanager webhook -> receiver -> recovery",
        "started_at": started,
        "rule": RULE_NAME,
        "for_seconds": for_seconds,
        "provider": args.provider,
        "direct_alertmanager_api_post": False,
    }
    run_id = os.urandom(6).hex()
    class_name = "alert-lifecycle-" + run_id[:8]
    timeline: dict[str, str] = {}
    delays: dict[str, float] = {}
    try:
        status, _ = _request("GET", f"{GATEWAY}/healthz")
        if status != 200:
            raise RuntimeError(f"gateway health returned {status}")
        status, info = _request(
            "GET",
            f"{GATEWAY}/api/admin/providers/{args.provider}/validate",
            headers=admin,
        )
        if status != 200:
            raise RuntimeError(f"provider lookup returned {status}: {info}")
        if not info.get("enabled"):
            status, _ = _request(
                "PATCH",
                f"{GATEWAY}/api/admin/providers/{args.provider}",
                {"enabled": True},
                admin,
            )
            if status != 200:
                raise RuntimeError(f"could not enable provider: {status}")
        class_payload = {
            "description": "Temporary class for the Prometheus alert lifecycle drill",
            "enabled": True,
            "preferences": [{"provider": args.provider, "priority": 1, "weight": 1.0}],
            "max_attempts": 1,
            "hedge_enabled": False,
        }
        status, body = _request(
            "PUT",
            f"{GATEWAY}/api/admin/request-classes/{class_name}",
            class_payload,
            admin,
        )
        if status not in (200, 201):
            raise RuntimeError(f"could not create request class: {status} {body}")
        _request("DELETE", f"{GATEWAY}/internal/chaos/{args.provider}", headers=chaos)
        _request(
            "POST", f"{GATEWAY}/api/admin/breakers/{args.provider}/reset", {}, admin
        )
        _request("POST", f"{RECEIVER}/reset", {})
        ok, _ = _wait(lambda: _breaker_state(args.provider) < 2, 30)
        if not ok:
            raise RuntimeError("breaker did not start closed")
        status, body = _request(
            "POST",
            f"{GATEWAY}/internal/chaos",
            {
                "provider": args.provider,
                "mode": "server_error",
                "rate": 1.0,
                "duration_seconds": 300,
                "note": "alert lifecycle drill",
            },
            chaos,
        )
        if status != 200:
            raise RuntimeError(f"chaos injection failed: {status} {body}")
        # Force enough failures to cross the default ten-observation breaker
        # threshold; a forced single-provider class prevents failover success.
        statuses: list[int] = []
        breaker_states: list[str] = []
        for index in range(12):
            status, probe_body = _request(
                "POST",
                f"{GATEWAY}/v1/chat/completions",
                {
                    "model": "smart-chat",
                    "messages": [
                        {
                            "role": "user",
                            "content": f"alert lifecycle {run_id} failure {index}",
                        }
                    ],
                    "max_tokens": 4,
                    "request_class": class_name,
                    "feature": f"alert-lifecycle-{run_id}",
                },
                auth,
            )
            statuses.append(status)
            if status < 500:
                raise RuntimeError(
                    f"failure probe unexpectedly returned {status}; provider="
                    f"{probe_body.get('gateway', {}).get('provider') if isinstance(probe_body, dict) else '?'}"
                )
            state = _admin_breaker_state(args.provider, admin)
            breaker_states.append(state)
            if state == "open":
                break
        result["probe_statuses"] = statuses
        result["breaker_states"] = breaker_states
        if not breaker_states or breaker_states[-1] != "open":
            raise RuntimeError(
                f"breaker did not open during the failure probes: {breaker_states}"
            )
        ok, elapsed = _wait(lambda: _breaker_state(args.provider) >= 2, 30)
        if not ok:
            raise RuntimeError(
                f"breaker did not open; metric={_breaker_state(args.provider)}"
            )
        timeline["condition_true_at"] = _iso()
        delays["failures_to_condition_s"] = round(elapsed, 2)
        ok, pending_elapsed = _wait(
            lambda: _rule().get("state") == "pending", args.timeout
        )
        if not ok:
            raise RuntimeError(f"rule never became pending: {_rule().get('state')}")
        timeline["rule_pending_at"] = _iso()
        delays["condition_to_pending_s"] = round(pending_elapsed, 2)
        ok, firing_elapsed = _wait(
            lambda: _rule().get("state") == "firing", args.timeout
        )
        if not ok:
            raise RuntimeError(f"rule never fired: {_rule().get('state')}")
        timeline["rule_firing_at"] = _iso()
        delays["pending_to_firing_s"] = round(firing_elapsed, 2)
        ok, delivery_elapsed = _wait(
            lambda: any(
                _alert_matches(alert, args.provider, "firing")
                and alert.get("path") == "/alerts"
                for alert in _receiver_alerts()
            ),
            args.timeout,
        )
        if not ok:
            raise RuntimeError("receiver never got the warning alert")
        timeline["delivered_at"] = _iso()
        delays["firing_to_delivery_s"] = round(delivery_elapsed, 2)
        fired = [
            alert
            for alert in _receiver_alerts()
            if _alert_matches(alert, args.provider, "firing")
        ]
        result["delivered"] = [
            {
                "path": alert.get("path"),
                "status": alert.get("status"),
                "labels": alert.get("labels"),
                "annotations": alert.get("annotations"),
            }
            for alert in fired
        ]
        # Clear the condition and require both the rule and the notification to
        # recover. Time resolution from the clear, not from the later inactive
        # observation, otherwise clear_to_resolved_s silently measures
        # inactive_to_resolved_s.
        clear_started = time.perf_counter()
        _request("DELETE", f"{GATEWAY}/internal/chaos/{args.provider}", headers=chaos)
        _request(
            "POST", f"{GATEWAY}/api/admin/breakers/{args.provider}/reset", {}, admin
        )
        timeline["condition_cleared_at"] = _iso()
        ok, inactive_elapsed = _wait(
            lambda: _rule().get("state") == "inactive", args.timeout
        )
        if not ok:
            raise RuntimeError(f"rule did not become inactive: {_rule().get('state')}")
        timeline["rule_inactive_at"] = _iso()
        delays["clear_to_inactive_s"] = round(inactive_elapsed, 2)
        ok, resolved_elapsed = _wait(
            lambda: any(
                _alert_matches(alert, args.provider, "resolved")
                for alert in _receiver_alerts()
            ),
            args.timeout,
        )
        if not ok:
            raise RuntimeError("receiver never got the resolved notification")
        timeline["resolved_delivered_at"] = _iso()
        delays["inactive_to_resolved_s"] = round(resolved_elapsed, 2)
        delays["clear_to_resolved_s"] = round(time.perf_counter() - clear_started, 2)
        resolved = [
            alert
            for alert in _receiver_alerts()
            if _alert_matches(alert, args.provider, "resolved")
        ]
        result["resolved"] = [
            {
                "path": alert.get("path"),
                "status": alert.get("status"),
                "labels": alert.get("labels"),
            }
            for alert in resolved
        ]
        result["timeline"] = timeline
        result["delays"] = delays
        result["severity_routing"] = {
            "expected_path": "/alerts",
            "observed_paths": sorted(
                {alert.get("path") for alert in fired if alert.get("path")}
            ),
        }
        result["passed"] = bool(
            fired
            and all(alert.get("path") == "/alerts" for alert in fired)
            and any(alert.get("status") == "resolved" for alert in resolved)
            and delays["pending_to_firing_s"] >= max(0.0, for_seconds - 15.0)
            and delays["condition_to_pending_s"] >= 0
            and delays["inactive_to_resolved_s"] >= 0
            and delays["clear_to_resolved_s"] >= delays["clear_to_inactive_s"]
        )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["passed"] = False
        _request("DELETE", f"{GATEWAY}/internal/chaos/{args.provider}", headers=chaos)
        _request(
            "POST", f"{GATEWAY}/api/admin/breakers/{args.provider}/reset", {}, admin
        )
    finally:
        _request(
            "DELETE", f"{GATEWAY}/api/admin/request-classes/{class_name}", headers=admin
        )
    result["finished_at"] = _iso()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "output": str(output),
                "passed": result["passed"],
                "error": result.get("error"),
                "delays": result.get("delays"),
            },
            indent=2,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
