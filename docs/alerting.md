# Alerting and delivery drill

Prometheus evaluates six alert rules from `docker/prometheus/alerts.yml`.
Alertmanager routes them to a small webhook receiver, and
`scripts/alerting_e2e.py` exercises the delivery path end to end. The rules are
validated separately with `promtool`.

## Rules

| Alert | Expression intent | For | Severity |
| --- | --- | ---: | --- |
| `SHGHighErrorRatio` | non-success request rate / total request rate > 5% | 5m | warning |
| `SHGProviderCircuitOpen` | max breaker state by provider ≥ 2 | 1m | warning |
| `SHGHighP95Latency` | histogram p95 end-to-end latency > 5 s | 10m | warning |
| `SHGBudgetRejections` | budget-rejection rate > 0 over 10m | 5m | info |
| `SHGQueueBacklog` | pending queue depth > 100 | 10m | warning |
| `SHGNoSuccessfulRequests` | request rate > 0 and success rate == 0 over 10m | 10m | critical |

All rules carry `service=self-healing-llm-gateway`; the circuit-breaker rule is
grouped by `provider`. `promtool check rules` reports **SUCCESS: 6 rules found**
(`docs/evidence/promtool-alerts-20261130T0309Z.json`).

## Routing

`docker/alertmanager/alertmanager.yml` routes:

- `severity="critical"` to the `critical` receiver at `POST /critical`;
- `severity=~"warning|info"` to the `default` receiver at `POST /alerts`;
- both webhooks send resolved notifications;
- grouping is by `alertname` and `service`, with a 2 s group wait, 5 s group
  interval and 1 h repeat interval.

The receiver is a small Python service with in-memory and JSONL persistence.
It exposes `/healthz`, `GET /alerts`, `GET /critical`, `POST /alerts`,
`POST /critical` and `POST /reset`. Its counters back the receiver-down check.

## Delivery result

Final evidence: `docs/evidence/alert-delivery-20261130T035106Z.json`.

| Check | Result |
| --- | --- |
| Rules submitted | 6 |
| Delivered firing notifications | 6 |
| Resolved notifications | 6 |
| Critical route | 1 (`SHGNoSuccessfulRequests`) |
| Default route | 5 (warnings + info) |
| Silence suppression | warning suppressed; silence created and later removed |
| Receiver down | delivery failure counter 0 → 1 |
| Receiver restored | failures 0 after recovery |
| Overall | PASS |

The drill posts labelled alerts to the Alertmanager v2 API, verifies the
receiver saw each one on the expected path, creates a silence for a warning,
sends `endsAt` for resolution, stops the receiver long enough to observe a
delivery failure, restores it and confirms recovery. It does not wait for
Prometheus to evaluate the production `for:` durations; that boundary is
explicit.

## Reproduce

With the Compose stack running and the receiver reachable:

```powershell
& backend\.venv\Scripts\python.exe scripts\alerting_e2e.py
```

The script is deterministic and writes timestamped JSON under `docs/evidence/`.
It never prints or writes Alertmanager credentials. The receiver is a local
test double, not a production pager; wire the same routes to the operator's
paging/email integration and keep the silence/acknowledgement procedure.
