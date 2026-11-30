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
explicit. It is kept as the **direct API routing/silence/receiver** test, not as
the real rule-lifecycle proof.

## Real Prometheus rule lifecycle

A separate drill, `scripts/alert_lifecycle.py`, drives a real gateway condition
and waits for the production rule, not a hand-posted alert. It:

1. sends failing requests until the mock-primary breaker opens;
2. stops probing as soon as the admin breaker state becomes `open` (continuing
   would route to a fallback provider and can produce a misleading 200);
3. polls Prometheus for `SHGProviderCircuitOpen` pending, then firing;
4. waits for Alertmanager to deliver to the configured receiver;
5. clears chaos, resets the breaker, waits for the rule to become inactive and
   for the resolved notification;
6. removes the temporary request class and chaos state.

The drill sets `direct_alertmanager_api_post: false`. A pass means the alert
was created by Prometheus rule evaluation and delivered by Alertmanager.

Final passing evidence: `docs/evidence/alert-lifecycle-20261130T194400Z.json`.
The earlier `alert-lifecycle-20261130T183608Z.json` is retained, but its
`clear_to_resolved_s` field was measured from the inactive wait. The corrected
run records both `inactive_to_resolved_s` and `clear_to_resolved_s`.

| Stage | Observed | Delay |
| --- | --- | ---: |
| First failed probe to condition true | 19:44:11.236 | 8.16 s from failures |
| Condition true to rule pending | 19:44:58.038 | 46.81 s |
| Pending to firing | 19:45:58.107 | **60.06 s** |
| Firing to receiver delivery | 19:45:58.128 | 0.02 s |
| Condition cleared to inactive | 19:46:58.356 | 60.12 s |
| Inactive to resolved delivery | 19:46:58.386 | 0.03 s |
| Condition cleared to resolved delivery | 19:46:58.386 | 60.22 s |

Observed labels were `alertname=SHGProviderCircuitOpen`,
`provider=mock-primary`, `service=self-healing-llm-gateway` and
`severity=warning`; the notification arrived on `/alerts`. Ten probe requests
returned 500; the breaker was closed for nine and open on the tenth. The
`for: 1m` duration was actually waited out: pending-to-firing was 60.06 s. The
condition-to-pending delay (46.81 s) is explained by the Prometheus rule group
interval of 30 s plus scrape/evaluation timing, not by an Alertmanager delay.

Three earlier attempts are retained as failed evidence
(`alert-lifecycle-20261130T183229Z.json`, `...183244Z.json`, `...183350Z.json`).
They failed because the chaos endpoint was called with the wrong method (405)
and because a fallback provider returned 200 before the breaker could open.
Those failures drove the corrected probe stop condition; they are not hidden.

This real lifecycle proof covers **one warning rule**. The direct API drill
separately proves critical-versus-default routing, silence suppression and the
receiver-down failure count. Grouping and repeat behaviour are configured
(`group_by`, `group_wait`, `group_interval`, `repeat_interval`) but were **not
behaviourally exercised** in this release; no evidence file asserts that two
alerts arrived in one grouped webhook or that a notification repeated. These are
related but distinct claims, and the passing lifecycle file does not prove every
rule, route, grouping or repeat.

## Reproduce

With the Compose stack running and the receiver reachable:

```powershell
& backend\.venv\Scripts\python.exe scripts\alerting_e2e.py
```

The script is deterministic and writes timestamped JSON under `docs/evidence/`.
It never prints or writes Alertmanager credentials. The receiver is a local
test double, not a production pager; wire the same routes to the operator's
paging/email integration and keep the silence/acknowledgement procedure.
