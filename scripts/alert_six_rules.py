"""Drive all six production Prometheus rules through real conditions and Alertmanager.

This is deliberately a slow drill: production `for:` windows are honoured. Each
phase drives actual gateway behavior (circuit breakers, errors, slow successes,
budget rejection, a deferred queue backlog, then sustained failure), observes
Prometheus pending/firing states, and waits for Alertmanager webhook delivery,
clearance, inactive rule state and a resolved notification. No alert is posted
to the Alertmanager API by this script.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
ALERTS = ROOT / "docker" / "prometheus" / "alerts.yml"
GATEWAY = os.environ.get("SHG_GATEWAY_URL", "http://127.0.0.1:8000").rstrip("/")
PROMETHEUS = os.environ.get("SHG_PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/")
RECEIVER = os.environ.get("SHG_ALERT_RECEIVER_URL", "http://127.0.0.1:9095").rstrip("/")
PROVIDERS = ("mock-primary", "mock-secondary", "mock-tertiary", "mock-fast")


def _request(
    method: str,
    url: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 45.0,
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            try:
                return response.status, json.loads(body or b"{}")
            except ValueError:
                return response.status, body.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, body


def _prom(expr: str) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"query": expr})
    status, payload = _request("GET", f"{PROMETHEUS}/api/v1/query?{query}")
    if status != 200 or payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {status} {str(payload)[:300]}")
    return payload["data"]["result"]


def _rule_document() -> dict[str, dict[str, Any]]:
    document = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    return {
        rule["alert"]: rule
        for group in document["groups"]
        for rule in group.get("rules", [])
        if "alert" in rule
    }


def _rules_api() -> dict[str, list[dict[str, Any]]]:
    status, payload = _request("GET", f"{PROMETHEUS}/api/v1/rules")
    if status != 200:
        raise RuntimeError(f"Prometheus rules API returned {status}")
    result: dict[str, list[dict[str, Any]]] = {}
    for group in payload["data"]["groups"]:
        for rule in group["rules"]:
            if rule.get("type") == "alerting" or "alert" in rule:
                result.setdefault(rule["name"], []).append(rule)
    return result


def _rule_states(name: str) -> list[dict[str, Any]]:
    return [
        {
            "state": rule.get("state"),
            "alerts": [
                {
                    "state": alert.get("state"),
                    "labels": alert.get("labels", {}),
                    "activeAt": alert.get("activeAt"),
                }
                for alert in rule.get("alerts", [])
            ],
            "lastEvaluation": rule.get("lastEvaluation"),
            "health": rule.get("health"),
        }
        for rule in _rules_api().get(name, [])
    ]


def _receiver_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in ("/alerts", "/critical"):
        status, payload = _request("GET", f"{RECEIVER}{path}")
        if status != 200:
            continue
        for index, record in enumerate(payload.get("alerts", [])):
            records.append({"path": path, "index": index, **record})
    records.sort(key=lambda row: str(row.get("received_at") or ""))
    return records


def _alerts(record: dict[str, Any]) -> list[dict[str, Any]]:
    return list(record.get("payload", {}).get("alerts", []) or [])


def _wait(predicate: Any, timeout: float, interval: float = 1.0) -> tuple[bool, float]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if predicate():
            return True, time.monotonic() - started
        time.sleep(interval)
    return False, time.monotonic() - started


def _iso() -> str:
    return datetime.now(UTC).isoformat()


def _since(value: str | None) -> float:
    if not value:
        return 0.0
    return max(0.0, (datetime.now(UTC) - datetime.fromisoformat(value)).total_seconds())


def _psql(sql: str) -> str:
    process = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            os.environ.get("POSTGRES_USER", "gateway"),
            "-d",
            os.environ.get("POSTGRES_DB", "gateway"),
            "-t",
            "-A",
            "-c",
            sql,
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=60,
    )
    if process.returncode != 0:
        raise RuntimeError(f"psql failed: {process.stderr[-500:]}")
    return process.stdout


def _matching_alerts(
    name: str, status: str, providers: set[str] | None = None
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for rule in _rule_states(name):
        for alert in rule["alerts"]:
            labels = alert.get("labels", {})
            if alert.get("state") != status:
                continue
            if providers is not None and labels.get("provider") not in providers:
                continue
            matches.append(alert)
    return matches


def _matching_deliveries(
    name: str, status: str, providers: set[str] | None = None
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for record in _receiver_records():
        payload_alerts = _alerts(record)
        for alert in payload_alerts:
            labels = alert.get("labels", {})
            if labels.get("alertname") != name or alert.get("status") != status:
                continue
            if providers is not None and labels.get("provider") not in providers:
                continue
            matches.append({"record": record, "alert": alert})
    return matches


def _wait_all_inactive(timeout: float) -> tuple[bool, float]:
    return _wait(
        lambda: all(
            rule.get("state") == "inactive"
            for rules in _rules_api().values()
            for rule in rules
        ),
        timeout,
        interval=2.0,
    )


def _wait_rule(
    name: str, status: str, providers: set[str] | None, timeout: float
) -> tuple[bool, float]:
    if status == "inactive":
        return _wait(
            lambda: not _matching_alerts(name, "pending", providers)
            and not _matching_alerts(name, "firing", providers),
            timeout,
            interval=2.0,
        )
    return _wait(
        lambda: bool(_matching_alerts(name, status, providers)), timeout, interval=2.0
    )


def _wait_delivery(
    name: str, status: str, providers: set[str] | None, timeout: float
) -> tuple[bool, float]:
    return _wait(
        lambda: bool(_matching_deliveries(name, status, providers)),
        timeout,
        interval=2.0,
    )


def _group_records(name: str, status: str) -> list[dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for record in _receiver_records():
        alerts = [
            alert
            for alert in _alerts(record)
            if alert.get("labels", {}).get("alertname") == name
            and alert.get("status") == status
        ]
        if not alerts:
            continue
        group_key = str(
            record.get("payload", {}).get("groupKey") or record.get("received_at")
        )
        candidate = {
            "received_at": record.get("received_at"),
            "path": record.get("path"),
            "groupKey": record.get("payload", {}).get("groupKey"),
            "groupLabels": record.get("payload", {}).get("groupLabels"),
            "commonLabels": record.get("payload", {}).get("commonLabels"),
            "externalURL": record.get("payload", {}).get("externalURL"),
            "alerts": [
                {
                    "labels": alert.get("labels"),
                    "annotations": alert.get("annotations"),
                    "status": alert.get("status"),
                    "startsAt": alert.get("startsAt"),
                    "endsAt": alert.get("endsAt"),
                    "generatorURL": alert.get("generatorURL"),
                }
                for alert in alerts
            ],
        }
        existing = result.get(group_key)
        if existing is None or len(candidate["alerts"]) > len(existing["alerts"]):
            result[group_key] = candidate
    return sorted(result.values(), key=lambda item: str(item.get("received_at") or ""))


def _phase_entry(name: str, for_seconds: float) -> dict[str, Any]:
    return {
        "rule": name,
        "for_seconds": for_seconds,
        "condition_started_at": None,
        "pending_at": None,
        "firing_at": None,
        "delivered_at": None,
        "cleared_at": None,
        "inactive_at": None,
        "resolved_delivered_at": None,
        "delays": {},
    }


def _drive_lifecycle(
    name: str,
    for_seconds: float,
    providers: set[str] | None,
    start_condition: Any,
    clear_condition: Any,
    *,
    timeout: float = 1300.0,
    settle_before_clear: float = 0.0,
) -> dict[str, Any]:
    entry = _phase_entry(name, for_seconds)
    entry["condition_started_at"] = _iso()
    started = time.perf_counter()
    start_condition()
    ok, elapsed = _wait_rule(name, "pending", providers, 300.0)
    if not ok:
        entry["error"] = "rule never became pending"
        entry["states"] = _rule_states(name)
        return entry
    entry["pending_at"] = _iso()
    entry["delays"]["condition_to_pending_s"] = round(elapsed, 2)
    ok, elapsed = _wait_rule(name, "firing", providers, timeout)
    if not ok:
        entry["error"] = "rule never fired"
        entry["states"] = _rule_states(name)
        return entry
    entry["firing_at"] = _iso()
    entry["delays"]["condition_to_firing_s"] = round(time.perf_counter() - started, 2)
    ok, elapsed = _wait_delivery(name, "firing", providers, 120.0)
    if not ok:
        entry["error"] = "Alertmanager never delivered firing notification"
        return entry
    entry["delivered_at"] = _iso()
    entry["delays"]["firing_to_delivery_s"] = round(elapsed, 2)
    if settle_before_clear:
        time.sleep(settle_before_clear)
    entry["firing_groups"] = _group_records(name, "firing")
    entry["cleared_at"] = _iso()
    clear_condition()
    ok, elapsed = _wait_rule(name, "inactive", providers, 180.0)
    if not ok:
        entry["error"] = "rule did not become inactive after clearance"
        entry["states"] = _rule_states(name)
        return entry
    entry["inactive_at"] = _iso()
    entry["delays"]["clear_to_inactive_s"] = round(elapsed, 2)
    ok, elapsed = _wait_delivery(name, "resolved", providers, 180.0)
    if not ok:
        entry["error"] = "Alertmanager never delivered resolved notification"
        return entry
    entry["resolved_delivered_at"] = _iso()
    entry["delays"]["inactive_to_resolved_s"] = round(elapsed, 2)
    entry["resolved_groups"] = _group_records(name, "resolved")
    entry["passed"] = True
    return entry


def _circuit_phase(
    admin: dict[str, str],
    chaos: dict[str, str],
    rules: dict[str, dict[str, Any]],
    run_id: str,
    api_key: str,
) -> dict[str, Any]:
    providers = {"mock-primary", "mock-secondary"}
    classes = {provider: f"alert-circuit-{run_id}-{provider}" for provider in providers}
    threads: list[Traffic] = []
    try:
        _reset(admin, chaos)
        for provider in providers:
            _set_class(admin, classes[provider], provider)
            _arm(chaos, provider, "server_error", seconds=600)
            thread = Traffic(
                api_key,
                f"alert-circuit-{run_id}-{provider}",
                classes[provider],
                interval=0.5,
            )
            thread.start()
            threads.append(thread)

        def clear() -> None:
            for thread in threads:
                thread.stop()
            _clear_chaos(chaos)
            _reset_breakers(admin)

        entry = _drive_lifecycle(
            "SHGProviderCircuitOpen",
            _for_seconds("SHGProviderCircuitOpen", rules),
            providers,
            lambda: None,
            clear,
            timeout=240.0,
            settle_before_clear=15.0,
        )
        entry["providers"] = sorted(providers)
        entry["grouping"] = {
            "group_count": len(entry.get("firing_groups", [])),
            "max_alerts_in_group": max(
                (
                    len(group.get("alerts", []))
                    for group in entry.get("firing_groups", [])
                ),
                default=0,
            ),
            "group_by": ["alertname", "service"],
        }
        entry["traffic"] = [thread.summary() for thread in threads]
        return entry
    finally:
        for thread in threads:
            thread.stop()
        for name in classes.values():
            _delete_class(admin, name)
        _reset(admin, chaos)


def _for_seconds(name: str, rules: dict[str, dict[str, Any]]) -> float:
    raw = str(rules[name].get("for", "0m"))
    if raw.endswith("m"):
        return float(raw[:-1]) * 60
    if raw.endswith("s"):
        return float(raw[:-1])
    return float(raw)


def _conditions_phase(
    admin: dict[str, str],
    chaos: dict[str, str],
    rules: dict[str, dict[str, Any]],
    run_id: str,
    api_key: str,
) -> dict[str, Any]:
    errors_class = f"alert-errors-{run_id}"
    slow_class = f"alert-slow-{run_id}"
    names = [
        "SHGHighErrorRatio",
        "SHGHighP95Latency",
        "SHGBudgetRejections",
        "SHGQueueBacklog",
    ]
    phase_started = time.perf_counter()
    phase_started_at = _iso()
    threads: list[Traffic] = []
    budget_timer: threading.Timer | None = None
    budget_result: dict[str, Any] = {}
    budget_tenant: str | None = None
    queue_tenant: str | None = None
    queue_prefix = f"alert-{run_id}"
    entries: dict[str, dict[str, Any]] = {}
    try:
        _reset(admin, chaos)
        _set_class(admin, errors_class, "mock-primary")
        _set_class(admin, slow_class, "mock-secondary")
        _arm(chaos, "mock-primary", "server_error", seconds=1500)
        _arm(chaos, "mock-secondary", "slow", latency_ms=6000, seconds=1500)
        for index in range(2):
            thread = Traffic(
                api_key,
                f"alert-errors-{run_id}",
                errors_class,
                interval=0.5,
            )
            thread.start()
            threads.append(thread)
        for index in range(2):
            thread = Traffic(
                api_key,
                f"alert-slow-{run_id}",
                slow_class,
                interval=0.0,
            )
            thread.start()
            threads.append(thread)

        budget_tenant, budget_key = _create_tenant(
            admin, budget=0.000001, name=f"alert-budget-{run_id}"
        )
        queue_tenant, _ = _create_tenant(
            admin, budget=None, name=f"alert-queue-{run_id}"
        )
        _psql(
            "INSERT INTO queue_jobs (id, tenant_id, idempotency_key, state, payload, attempts, max_attempts, next_attempt_at, created_at, updated_at) "
            "SELECT gen_random_uuid()::text, '"
            + queue_tenant
            + "', '"
            + queue_prefix
            + "-' || g, 'pending', '{}'::json, 0, 5, now() + interval '2 hours', now(), now() "
            "FROM generate_series(1, 120) AS g;"
        )

        def reject_once() -> None:
            status, payload = _request(
                "POST",
                f"{GATEWAY}/v1/chat/completions",
                {
                    "model": "smart-chat",
                    "messages": [{"role": "user", "content": "alert budget rejection"}],
                    "max_tokens": 4,
                    "feature": f"alert-budget-{run_id}",
                    "cache": False,
                },
                {"X-API-Key": budget_key},
            )
            budget_result.update({"status": status, "payload": str(payload)[:500]})

        budget_timer = threading.Timer(480.0, reject_once)
        budget_timer.start()

        for name in names:
            entries[name] = _phase_entry(name, _for_seconds(name, rules))
            entries[name]["condition_started_at"] = phase_started_at

        for name in names:
            entry = entries[name]
            ok, elapsed = _wait_rule(name, "pending", None, 1200.0)
            if not ok:
                entry["error"] = "rule never became pending"
                entry["states"] = _rule_states(name)
                continue
            entry["pending_at"] = _iso()
            entry["delays"]["condition_to_pending_s"] = round(
                time.perf_counter() - phase_started, 2
            )
            ok, elapsed = _wait_rule(name, "firing", None, 1200.0)
            if not ok:
                entry["error"] = "rule never fired"
                entry["states"] = _rule_states(name)
                continue
            entry["firing_at"] = _iso()
            entry["delays"]["condition_to_firing_s"] = round(
                time.perf_counter() - phase_started, 2
            )
            ok, elapsed = _wait_delivery(name, "firing", None, 180.0)
            if not ok:
                entry["error"] = "Alertmanager never delivered firing notification"
                continue
            entry["delivered_at"] = _iso()
            entry["delays"]["firing_to_delivery_s"] = round(elapsed, 2)
            entry["firing_groups"] = _group_records(name, "firing")

        if budget_timer is not None:
            budget_timer.cancel()
        for thread in threads:
            thread.stop()
        clear_started = time.perf_counter()
        _clear_chaos(chaos)
        _reset_breakers(admin)
        _psql(
            "DELETE FROM queue_jobs WHERE idempotency_key LIKE '"
            + queue_prefix
            + "-%';"
        )
        if budget_tenant:
            _deactivate_tenant(admin, budget_tenant)
        if queue_tenant:
            _deactivate_tenant(admin, queue_tenant)

        for name in names:
            entry = entries[name]
            entry["cleared_at"] = _iso()
            if entry.get("error"):
                continue
            ok, elapsed = _wait_rule(name, "inactive", None, 720.0)
            if not ok:
                entry["error"] = "rule did not become inactive after clearance"
                entry["states"] = _rule_states(name)
                continue
            entry["inactive_at"] = _iso()
            entry["delays"]["clear_to_inactive_s"] = round(
                time.perf_counter() - clear_started, 2
            )
            ok, elapsed = _wait_delivery(name, "resolved", None, 180.0)
            if not ok:
                entry["error"] = "Alertmanager never delivered resolved notification"
                continue
            entry["resolved_delivered_at"] = _iso()
            entry["delays"]["inactive_to_resolved_s"] = round(elapsed, 2)
            entry["resolved_groups"] = _group_records(name, "resolved")
            entry["passed"] = True
        return {
            "budget_rejection": budget_result,
            "traffic": [thread.summary() for thread in threads],
            "rules": entries,
        }
    finally:
        if budget_timer is not None:
            budget_timer.cancel()
        for thread in threads:
            thread.stop()
        _reset(admin, chaos)
        _psql(
            "DELETE FROM queue_jobs WHERE idempotency_key LIKE '"
            + queue_prefix
            + "-%';"
        )
        if budget_tenant:
            _deactivate_tenant(admin, budget_tenant)
        if queue_tenant:
            _deactivate_tenant(admin, queue_tenant)
        _delete_class(admin, errors_class)
        _delete_class(admin, slow_class)


class Traffic(threading.Thread):
    """One closed-loop HTTP client; counts statuses without hiding failures."""

    def __init__(
        self,
        key: str,
        feature: str,
        request_class: str,
        interval: float = 0.5,
        model: str = "smart-chat",
    ) -> None:
        super().__init__(daemon=True)
        self.key = key
        self.feature = feature
        self.request_class = request_class
        self.model = model
        self.interval = interval
        self.stop_event = threading.Event()
        self.counts: Counter[str] = Counter()
        self.started_at = _iso()
        self.finished_at: str | None = None
        self.first_error: str | None = None
        self.total = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                status, payload = _request(
                    "POST",
                    f"{GATEWAY}/v1/chat/completions",
                    {
                        "model": self.model,
                        "messages": [
                            {
                                "role": "user",
                                "content": f"alert drill {self.feature} {time.time()}",
                            }
                        ],
                        "max_tokens": 4,
                        "temperature": 0,
                        "feature": self.feature,
                        "request_class": self.request_class,
                        "cache": False,
                    },
                    {"X-API-Key": self.key},
                    timeout=40.0,
                )
                self.counts[str(status)] += 1
                self.total += 1
                if status != 200 and self.first_error is None:
                    self.first_error = (
                        json.dumps(payload)[:500]
                        if not isinstance(payload, str)
                        else payload[:500]
                    )
            except Exception as exc:  # noqa: BLE001 - traffic failures are evidence, not control flow
                self.counts["transport_error"] += 1
                self.total += 1
                if self.first_error is None:
                    self.first_error = f"{type(exc).__name__}: {exc}"[:500]
            elapsed = time.monotonic() - started
            self.stop_event.wait(max(0.0, self.interval - elapsed))
        self.finished_at = _iso()

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=60)

    def summary(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "requests": self.total,
            "status_counts": dict(sorted(self.counts.items())),
            "first_error": self.first_error,
        }


def _json_body(status: int, payload: Any) -> str:
    return json.dumps({"status": status, "body": payload}, sort_keys=True)[:800]


def _create_tenant(
    admin: dict[str, str], *, budget: float | None, name: str
) -> tuple[str, str]:
    status, tenant = _request(
        "POST",
        f"{GATEWAY}/api/admin/tenants",
        {
            "name": name,
            "rate_limit_rpm": 100_000,
            "daily_budget_usd": budget,
            "monthly_budget_usd": budget,
            "cache_enabled": False,
        },
        admin,
    )
    if status not in (200, 201):
        raise RuntimeError(f"tenant creation failed: {_json_body(status, tenant)}")
    status, key = _request(
        "POST",
        f"{GATEWAY}/api/admin/tenants/{tenant['id']}/keys",
        {"name": "alert-drill"},
        admin,
    )
    if status not in (200, 201):
        raise RuntimeError(f"key creation failed: {_json_body(status, key)}")
    return str(tenant["id"]), str(key["api_key"])


def _deactivate_tenant(admin: dict[str, str], tenant_id: str) -> None:
    _request(
        "PATCH", f"{GATEWAY}/api/admin/tenants/{tenant_id}", {"is_active": False}, admin
    )


def _set_class(admin: dict[str, str], name: str, provider: str) -> None:
    _request(
        "PATCH", f"{GATEWAY}/api/admin/providers/{provider}", {"enabled": True}, admin
    )
    status, payload = _request(
        "PUT",
        f"{GATEWAY}/api/admin/request-classes/{name}",
        {
            "description": "alert lifecycle drill",
            "preferences": [{"provider": provider, "priority": 1, "weight": 1.0}],
            "max_attempts": 1,
            "enabled": True,
            "hedge_enabled": False,
        },
        admin,
    )
    if status != 200:
        raise RuntimeError(
            f"request class {name} failed: {_json_body(status, payload)}"
        )


def _delete_class(admin: dict[str, str], name: str) -> None:
    _request("DELETE", f"{GATEWAY}/api/admin/request-classes/{name}", headers=admin)


def _arm(
    chaos: dict[str, str],
    provider: str,
    mode: str,
    latency_ms: int = 0,
    seconds: int = 1500,
) -> None:
    status, payload = _request(
        "POST",
        f"{GATEWAY}/internal/chaos",
        {
            "provider": provider,
            "mode": mode,
            "rate": 1.0,
            "latency_ms": latency_ms,
            "duration_seconds": seconds,
            "note": "real alert lifecycle drill",
        },
        chaos,
    )
    if status not in (200, 201):
        raise RuntimeError(f"chaos arm failed: {_json_body(status, payload)}")


def _clear_chaos(chaos: dict[str, str]) -> None:
    for provider in PROVIDERS:
        _request("DELETE", f"{GATEWAY}/internal/chaos/{provider}", headers=chaos)


def _reset_breakers(admin: dict[str, str]) -> None:
    status, payload = _request("GET", f"{GATEWAY}/api/admin/providers", headers=admin)
    if status != 200:
        return
    for row in payload.get("providers", []):
        _request("POST", f"{GATEWAY}/api/admin/breakers/{row['name']}/reset", {}, admin)
        _request(
            "POST",
            f"{GATEWAY}/api/admin/providers/{row['name']}/health/reset",
            {},
            admin,
        )


def _reset(admin: dict[str, str], chaos: dict[str, str]) -> None:
    _clear_chaos(chaos)
    _reset_breakers(admin)


def _budget_counter(tenant_name: str) -> dict[str, float]:
    """Read the labelled rejection counter; absent series are not zero evidence."""
    rows = _prom('shg_budget_rejected_total{tenant="' + tenant_name + '"}')
    result: dict[str, float] = {}
    for row in rows:
        scope = (row.get("metric") or {}).get("scope")
        if scope:
            result[scope] = float(row["value"][1])
    return result


def _conditions_phase_v2(
    admin: dict[str, str],
    chaos: dict[str, str],
    rules: dict[str, dict[str, Any]],
    run_id: str,
    api_key: str,
) -> dict[str, Any]:
    errors_class = f"alert-errors-{run_id}"
    slow_class = f"alert-slow-{run_id}"
    names = [
        "SHGHighErrorRatio",
        "SHGHighP95Latency",
        "SHGBudgetRejections",
        "SHGQueueBacklog",
    ]
    phase_started = time.perf_counter()
    phase_started_at = _iso()
    threads: list[Traffic] = []
    budget_timer: threading.Timer | None = None
    budget_result: dict[str, Any] = {}
    budget_tenant: str | None = None
    queue_tenant: str | None = None
    queue_prefix = f"alert-{run_id}"
    entries: dict[str, dict[str, Any]] = {}
    try:
        _reset(admin, chaos)
        _set_class(admin, errors_class, "mock-primary")
        _set_class(admin, slow_class, "mock-fast")
        for provider in ("mock-primary", "mock-secondary", "mock-tertiary"):
            _arm(chaos, provider, "server_error", seconds=1500)
        _arm(chaos, "mock-fast", "slow", latency_ms=6000, seconds=1500)
        for _ in range(2):
            thread = Traffic(
                api_key, f"alert-errors-{run_id}", errors_class, interval=0.5
            )
            thread.start()
            threads.append(thread)
        for _ in range(4):
            thread = Traffic(
                api_key,
                f"alert-slow-{run_id}",
                slow_class,
                interval=0.0,
                model="fast-chat",
            )
            thread.start()
            threads.append(thread)

        budget_tenant_name = f"alert-budget-{run_id}"
        budget_tenant, budget_key = _create_tenant(
            admin, budget=0.000001, name=budget_tenant_name
        )
        queue_tenant, _ = _create_tenant(
            admin, budget=None, name=f"alert-queue-{run_id}"
        )
        _psql(
            "INSERT INTO queue_jobs (id, tenant_id, idempotency_key, state, payload, attempts, max_attempts, next_attempt_at, created_at, updated_at) "
            "SELECT gen_random_uuid()::text, '"
            + queue_tenant
            + "', '"
            + queue_prefix
            + "-' || g, 'pending', '{}'::json, 0, 5, now() + interval '2 hours', now(), now() "
            "FROM generate_series(1, 120) AS g;"
        )

        def reject_once() -> None:
            budget_result["counter_before"] = _budget_counter(budget_tenant_name)
            body = {
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "alert budget rejection"}],
                "max_tokens": 4,
                "feature": f"alert-budget-{run_id}",
                "cache": False,
            }
            # Exactly one real rejection. The labelled counter is created at
            # zero during tenant creation, so the first increment is observable
            # and the alert drill must not depend on a second rejection.
            status, payload = _request(
                "POST",
                f"{GATEWAY}/v1/chat/completions",
                body,
                {"X-API-Key": budget_key},
            )
            before = budget_result.get("counter_before") or {}
            after = _budget_counter(budget_tenant_name)
            waited = 0.0
            # Prometheus scrapes every 10 s; poll the series rather than
            # assuming the first increment is already visible. Still exactly
            # one real rejection: this is observation, not a second request.
            while sum(after.values()) <= sum(before.values()) and waited < 30.0:
                time.sleep(2.0)
                waited += 2.0
                after = _budget_counter(budget_tenant_name)
            budget_result.update(
                {
                    "status": status,
                    "payload": str(payload)[:500],
                    "counter_after": after,
                    "counter_wait_seconds": waited,
                    "rejection_count": 1,
                }
            )

        budget_timer = threading.Timer(480.0, reject_once)
        budget_timer.start()
        for name in names:
            entries[name] = _phase_entry(name, _for_seconds(name, rules))
            entries[name]["condition_started_at"] = phase_started_at

        deadline = time.monotonic() + 1300.0
        while time.monotonic() < deadline:
            for name in names:
                entry = entries[name]
                firing = _matching_alerts(name, "firing", None)
                active = firing or _matching_alerts(name, "pending", None)
                if active and entry["pending_at"] is None:
                    entry["pending_at"] = active[0].get("activeAt") or _iso()
                    entry["delays"]["condition_to_pending_s"] = round(
                        time.perf_counter() - phase_started, 2
                    )
                if firing and entry["firing_at"] is None:
                    entry["firing_at"] = _iso()
                    entry["delays"]["condition_to_firing_s"] = round(
                        time.perf_counter() - phase_started, 2
                    )
                if entry["delivered_at"] is None and _matching_deliveries(
                    name, "firing", None
                ):
                    entry["delivered_at"] = _iso()
                    entry["delays"]["firing_to_delivery_s"] = round(
                        _since(entry["firing_at"]), 2
                    )
                    entry["firing_groups"] = _group_records(name, "firing")
            if all(entry.get("delivered_at") for entry in entries.values()):
                break
            time.sleep(2.0)

        if budget_timer is not None:
            budget_timer.cancel()
        for thread in threads:
            thread.stop()
        clear_started = time.perf_counter()
        _clear_chaos(chaos)
        _reset_breakers(admin)
        _psql(
            "DELETE FROM queue_jobs WHERE idempotency_key LIKE '"
            + queue_prefix
            + "-%';"
        )
        if budget_tenant:
            _deactivate_tenant(admin, budget_tenant)
        if queue_tenant:
            _deactivate_tenant(admin, queue_tenant)
        for entry in entries.values():
            entry["cleared_at"] = _iso()

        inactive_deadline = time.monotonic() + 900.0
        while time.monotonic() < inactive_deadline:
            if all(
                _matching_alerts(name, "inactive", None)
                or not _matching_alerts(name, "firing", None)
                and not _matching_alerts(name, "pending", None)
                for name in names
            ):
                break
            time.sleep(2.0)
        for name in names:
            entry = entries[name]
            if entry.get("firing_at") is None or entry.get("delivered_at") is None:
                entry["error"] = "rule did not complete firing/delivery before timeout"
                entry["states"] = _rule_states(name)
                continue
            if _matching_alerts(name, "firing", None) or _matching_alerts(
                name, "pending", None
            ):
                entry["error"] = "rule did not become inactive after clearance"
                entry["states"] = _rule_states(name)
                continue
            entry["inactive_at"] = _iso()
            entry["delays"]["clear_to_inactive_s"] = round(
                time.perf_counter() - clear_started, 2
            )

        resolved_deadline = time.monotonic() + 240.0
        while time.monotonic() < resolved_deadline:
            if all(_matching_deliveries(name, "resolved", None) for name in names):
                break
            time.sleep(2.0)
        for name in names:
            entry = entries[name]
            if entry.get("error"):
                continue
            if not _matching_deliveries(name, "resolved", None):
                entry["error"] = "Alertmanager never delivered resolved notification"
                continue
            entry["resolved_delivered_at"] = _iso()
            entry["delays"]["inactive_to_resolved_s"] = round(
                _since(entry["inactive_at"]), 2
            )
            entry["resolved_groups"] = _group_records(name, "resolved")
            entry["passed"] = True

        return {
            "budget_rejection": budget_result,
            "budget_rejection_ok": (
                budget_result.get("status") == 402
                and budget_result.get("rejection_count") == 1
                and len(budget_result.get("counter_before") or {}) >= 2
                and sum((budget_result.get("counter_after") or {}).values())
                > sum((budget_result.get("counter_before") or {}).values())
            ),
            "traffic": [thread.summary() for thread in threads],
            "rules": entries,
        }
    finally:
        if budget_timer is not None:
            budget_timer.cancel()
        for thread in threads:
            thread.stop()
        _reset(admin, chaos)
        _psql(
            "DELETE FROM queue_jobs WHERE idempotency_key LIKE '"
            + queue_prefix
            + "-%';"
        )
        if budget_tenant:
            _deactivate_tenant(admin, budget_tenant)
        if queue_tenant:
            _deactivate_tenant(admin, queue_tenant)
        _delete_class(admin, errors_class)
        _delete_class(admin, slow_class)


def _no_success_phase(
    admin: dict[str, str],
    chaos: dict[str, str],
    rules: dict[str, dict[str, Any]],
    run_id: str,
    api_key: str,
) -> dict[str, Any]:
    class_name = f"alert-nosuccess-{run_id}"
    threads: list[Traffic] = []
    try:
        _reset(admin, chaos)
        _set_class(admin, class_name, "mock-primary")
        for provider in PROVIDERS:
            _arm(chaos, provider, "server_error", seconds=1800)
        for index in range(2):
            thread = Traffic(
                api_key, f"alert-nosuccess-{run_id}", class_name, interval=0.5
            )
            thread.start()
            threads.append(thread)

        def clear() -> None:
            for thread in threads:
                thread.stop()
            _reset(admin, chaos)
            # A success series can be born with the first recovery request.
            # One sample has no rate yet, so the numerator would stay zero and
            # the rule could not clear. Two requests separated by more than a
            # scrape interval make the recovery observable without pretending
            # the old failing traffic was clean.
            for attempt in range(2):
                _request(
                    "POST",
                    f"{GATEWAY}/v1/chat/completions",
                    {
                        "model": "smart-chat",
                        "messages": [
                            {
                                "role": "user",
                                "content": f"recovery success {attempt}",
                            }
                        ],
                        "max_tokens": 4,
                        "feature": f"alert-recovery-{run_id}",
                        "cache": False,
                    },
                    {"X-API-Key": api_key},
                )
                if attempt == 0:
                    time.sleep(11.0)

        entry = _drive_lifecycle(
            "SHGNoSuccessfulRequests",
            _for_seconds("SHGNoSuccessfulRequests", rules),
            None,
            lambda: None,
            clear,
            timeout=1500.0,
        )
        entry["traffic"] = [thread.summary() for thread in threads]
        entry["critical_paths"] = sorted(
            {group.get("path") for group in entry.get("firing_groups", [])}
        )
        entry["critical_routing_ok"] = entry["critical_paths"] == ["/critical"]
        return entry
    finally:
        for thread in threads:
            thread.stop()
        _reset(admin, chaos)
        _delete_class(admin, class_name)


def _preflight(
    admin: dict[str, str], chaos: dict[str, str], api_key: str
) -> dict[str, Any]:
    run_id = os.urandom(4).hex()
    result: dict[str, Any] = {}
    budget_tenant: str | None = None
    queue_tenant: str | None = None
    class_name = f"alert-preflight-{run_id}"
    try:
        _reset(admin, chaos)
        _set_class(admin, class_name, "mock-primary")
        result["class_row"] = [
            row
            for row in _request(
                "GET", f"{GATEWAY}/api/admin/request-classes", headers=admin
            )[1]["classes"]
            if row.get("name") == class_name
        ]
        _arm(chaos, "mock-primary", "server_error", seconds=30)
        status, payload = _request(
            "POST",
            f"{GATEWAY}/v1/chat/completions",
            {
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "preflight chaos"}],
                "max_tokens": 4,
                "feature": "alert-preflight",
                "request_class": class_name,
                "cache": False,
            },
            {"X-API-Key": api_key},
        )
        result["chaos_status"] = status
        result["chaos_response"] = str(payload)[:500]
        result["chaos_active"] = _request(
            "GET", f"{GATEWAY}/internal/chaos", headers=chaos
        )[1]
        _clear_chaos(chaos)
        _reset_breakers(admin)
        budget_tenant, budget_key = _create_tenant(
            admin, budget=0.000001, name=f"alert-preflight-budget-{run_id}"
        )
        status, payload = _request(
            "POST",
            f"{GATEWAY}/v1/chat/completions",
            {
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "preflight budget"}],
                "max_tokens": 4,
                "feature": "alert-preflight-budget",
                "cache": False,
            },
            {"X-API-Key": budget_key},
        )
        result["budget_status"] = status
        result["budget_payload"] = str(payload)[:300]
        queue_tenant, _ = _create_tenant(
            admin, budget=None, name=f"alert-preflight-queue-{run_id}"
        )
        _psql(
            "INSERT INTO queue_jobs (id, tenant_id, idempotency_key, state, payload, attempts, max_attempts, next_attempt_at, created_at, updated_at) "
            "SELECT gen_random_uuid()::text, '"
            + queue_tenant
            + "', 'preflight-"
            + run_id
            + "-' || g, 'pending', '{}'::json, 0, 5, now() + interval '2 hours', now(), now() "
            "FROM generate_series(1, 3) AS g;"
        )
        result["queue_rows"] = int(
            _psql(
                "SELECT count(*) FROM queue_jobs WHERE idempotency_key LIKE 'preflight-"
                + run_id
                + "-%';"
            ).strip()
        )
        result["queue_metric"] = _prom('sum(shg_queue_depth{state="pending"})')
        result["passed"] = bool(
            result["chaos_status"] != 200
            and result["budget_status"] != 200
            and result["queue_rows"] == 3
        )
        return result
    finally:
        _reset(admin, chaos)
        _psql(
            "DELETE FROM queue_jobs WHERE idempotency_key LIKE 'preflight-"
            + run_id
            + "-%';"
        )
        if budget_tenant:
            _deactivate_tenant(admin, budget_tenant)
        if queue_tenant:
            _deactivate_tenant(admin, queue_tenant)
        _delete_class(admin, class_name)


def _main_impl(args: argparse.Namespace) -> int:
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
    if args.preflight:
        result = _preflight(admin, chaos, api_key)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("passed") else 1
    rules = _rule_document()
    if args.circuit_only:
        return _run_circuit_only(admin, chaos, rules, api_key, args.output)
    return _run_suite(admin, chaos, api_key, args.output)


def _run_circuit_only(
    admin: dict[str, str],
    chaos: dict[str, str],
    rules: dict[str, dict[str, Any]],
    api_key: str,
    output_arg: Path | None,
) -> int:
    run_id = os.urandom(4).hex()
    output = output_arg or ROOT / "docs" / "evidence" / (
        "alert-circuit-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json"
    )
    result: dict[str, Any] = {
        "scenario": "clean_circuit_rule_lifecycle",
        "method": "real breaker-open condition -> Prometheus pending/firing -> Alertmanager -> receiver -> clear -> inactive -> resolved",
        "started_at": _iso(),
        "direct_alertmanager_api_post": False,
        "preconditions": {},
    }
    try:
        _reset(admin, chaos)
        providers = {"mock-primary", "mock-secondary"}
        clean, waited = _wait_rule(
            "SHGProviderCircuitOpen", "inactive", providers, 240.0
        )
        result["preconditions"] = {
            "clean": clean,
            "seconds": round(waited, 2),
        }
        if not clean:
            raise RuntimeError("circuit rule was not inactive before the drill")
        entry = _circuit_phase(admin, chaos, rules, run_id, api_key)
        result["lifecycle"] = entry
        result["passed"] = bool(
            entry.get("passed")
            and (entry.get("grouping") or {}).get("max_alerts_in_group", 0) >= 2
        )
    except Exception as exc:  # noqa: BLE001 - preserve partial evidence
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["passed"] = False
    finally:
        try:
            _reset(admin, chaos)
        except Exception:  # noqa: BLE001
            pass
        result["finished_at"] = _iso()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    "output": str(output),
                    "passed": result.get("passed"),
                    "error": result.get("error"),
                    "delays": (result.get("lifecycle") or {}).get("delays"),
                },
                indent=2,
            )
        )
    return 0 if result.get("passed") else 1


def _run_suite(
    admin: dict[str, str],
    chaos: dict[str, str],
    api_key: str,
    output_arg: Path | None,
) -> int:
    rules = _rule_document()
    expected = {
        "SHGHighErrorRatio",
        "SHGProviderCircuitOpen",
        "SHGHighP95Latency",
        "SHGBudgetRejections",
        "SHGQueueBacklog",
        "SHGNoSuccessfulRequests",
    }
    if set(rules) != expected:
        raise SystemExit(f"rule set mismatch: {sorted(set(rules) ^ expected)}")
    run_id = os.urandom(4).hex()
    output = output_arg or ROOT / "docs" / "evidence" / (
        "alert-six-rules-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json"
    )
    result: dict[str, Any] = {
        "scenario": "six_production_prometheus_rules_real_lifecycle",
        "method": "real gateway conditions -> Prometheus evaluation -> Alertmanager webhook -> receiver -> clear -> inactive -> resolved",
        "started_at": _iso(),
        "direct_alertmanager_api_post": False,
        "rules": {
            name: {"for": rules[name].get("for"), "expr": rules[name].get("expr")}
            for name in sorted(rules)
        },
        "circuit": None,
        "conditions": None,
        "no_success": None,
    }
    _request("POST", f"{RECEIVER}/reset", {})
    try:
        result["circuit"] = _circuit_phase(admin, chaos, rules, run_id, api_key)
        wait_started = time.perf_counter()
        clean, _ = _wait_all_inactive(600.0)
        result["interphase_wait"] = {
            "clean": clean,
            "seconds": round(time.perf_counter() - wait_started, 2),
        }
        result["conditions"] = _conditions_phase_v2(
            admin, chaos, rules, run_id, api_key
        )
        result["no_success"] = _no_success_phase(admin, chaos, rules, run_id, api_key)
    except Exception as exc:  # noqa: BLE001 - preserve partial evidence
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            _reset(admin, chaos)
        except Exception:  # noqa: BLE001
            pass
        result["finished_at"] = _iso()
        entries = []
        circuit = result.get("circuit") or {}
        entries.append(circuit)
        conditions = result.get("conditions") or {}
        entries.extend(conditions.get("rules", {}).values())
        entries.append(result.get("no_success") or {})
        result["lifecycles"] = [
            {
                "rule": entry.get("rule"),
                "passed": bool(entry.get("passed")),
                "error": entry.get("error"),
                "delays": entry.get("delays"),
            }
            for entry in entries
        ]
        result["passed"] = bool(
            all(entry.get("passed") for entry in entries if entry.get("rule"))
            and len([entry for entry in entries if entry.get("passed")]) == 6
            and (circuit.get("grouping") or {}).get("max_alerts_in_group", 0) >= 2
            and (result.get("conditions") or {}).get("budget_rejection_ok")
            and (result.get("no_success") or {}).get("critical_routing_ok")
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
                    "lifecycles": result["lifecycles"],
                },
                indent=2,
            )
        )
    return 0 if result.get("passed") else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--circuit-only", action="store_true")
    return _main_impl(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
