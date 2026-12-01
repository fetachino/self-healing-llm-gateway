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

## Six-rule real lifecycle

`scripts/alert_six_rules.py` drives the production conditions for all six rules,
waits for Prometheus to evaluate the rule and its `for:` duration, and only then
requires Alertmanager delivery, clearance, an inactive rule, and a resolved
notification. It never posts an alert to the Alertmanager API; the evidence
records `direct_alertmanager_api_post: false`.

Final evidence: `docs/evidence/alert-six-rules-20261130T210039Z.json`
(passed: true, 21:00:39-21:49:33 UTC). The six-rule run's circuit entry began
while a previous circuit condition was still firing, so its own
condition-to-pending and condition-to-firing fields are not used. A separate
clean-state run, docs/evidence/alert-circuit-20261130T215159Z.json, waited for
the circuit rule to be inactive first and supplies those two fields
(preconditions.clean: true).

| Rule | Condition | Pending | Firing | Delivery | Inactive | Resolved | Route |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| SHGHighErrorRatio | 21:06:28.367 | 60.31 s | 359.62 s | 0.03 s | 348.52 s | 0.22 s | /alerts |
| SHGHighP95Latency | 21:06:28.367 | 60.38 s | 659.69 s | 0.03 s | 348.55 s | 0.32 s | /alerts |
| SHGQueueBacklog | 21:06:28.367 | 60.50 s | 659.83 s | 0.02 s | 348.61 s | 0.39 s | /alerts |
| SHGBudgetRejections | 21:06:28.367 | 959.44 s | 1259.90 s | 0.04 s | 348.58 s | 0.35 s | /alerts |
| SHGNoSuccessfulRequests | 21:33:30.712 | 296.59 s | 898.14 s | 0.19 s | 58.97 s | 4.23 s | /critical |
| SHGProviderCircuitOpen (clean) | 21:52:00.160 | 58.56 s | 117.21 s | 0.03 s | 44.70 s | 0.03 s | /alerts |

The condition-to-firing delays include the production for: values (5m, 10m and
1m); they are not Alertmanager delays. The condition-to-pending column is the
observed time from the first real condition to Prometheus reporting pending.
The error, latency and queue rules had already been active in the preceding
circuit run's aftermath, so their pending state appeared after roughly two 30 s
evaluation cycles (60.3-60.5 s here, not a configured threshold).
The no-success condition waited its success-rate window before pending; the
budget rule waited its 10m rate window and 5m for:.

### Budget rejection caveat

The budget rule was delivered from two real gateway 402 budget_exceeded
responses, and conditions.budget_rejection.status is 402. The timer's first
rejection occurred at 21:14:28, but the deployment then running predated this
release's counter-initialization fix: a per-tenant Prometheus counter is born at
its first increment, so rate() does not see that first event. The drill sent a
second real rejection to make the counter increase observable. The application
now pre-creates the labelled counter children at zero in the tenant-create path
(backend/app/api/admin.py), and
test_tenant_creation_initializes_budget_rejection_series covers it. The image
was rebuilt after that fix and a live tenant creation then exposed both
`daily` and `monthly` children at 0. The six-rule lifecycle above predates that
rebuild, so its second 402 is retained as part of the historical run; a future
drill against the fixed image does not need it.

A fixed-image rerun on 2026-12-01 (`alert-six-rules-fixed-budget-20261201T003534Z.json`)
passed the budget check with exactly one real 402 and a counter that moved from
0 to 1, but failed the suite 5/6: `SHGNoSuccessfulRequests` never became inactive.
The recovery request succeeded, but it created a new success series; one sample
has no `rate()`, so the numerator stayed at zero until the old failing traffic
aged out of the 10-minute denominator, beyond the harness wait. This is a
harness defect, not an application alert failure. The recovery probe now sends
two successes separated by more than a scrape interval. The complete rerun
(`alert-six-rules-fixed-budget-20261201T012137Z.json`) passed 6/6: the budget
rule saw exactly one real 402 and the daily counter move 0→1, the no-success
rule cleared 48.72 s after the two healthy requests, all six delivered and
resolved, `/critical` was used for the critical rule, and the circuit group had
2 alerts. The failed JSON is retained and is not counted as a pass.

### Grouping, duplicates and repeat

The receiver recorded one grouped circuit webhook containing four distinct
provider alert instances; Alertmanager grouped by alertname and service
(max_alerts_in_group: 4). The receiver also recorded the same four-alert group
twice, 30 s apart (21:13:27 and 21:13:57), and later identical updates. The
receiver stores every raw delivery instead of deduplicating, so duplicate group
deliveries remain visible; this shows delivery behaviour, not incident
deduplication. It is not proof of the 1 h repeat_interval: no notification was
observed at the repeat interval.

The direct Alertmanager API drill
(docs/evidence/alert-delivery-20261130T035106Z.json) remains a separate,
accurately labelled test of critical/default routing, a warning silence, and
receiver-down/recovery. It does not prove real for: durations. It is retained as
evidence for those capabilities, not merged into the six-rule claim.

### Silence expiry and repeat, direct API

A separate direct API drill, scripts/alert_repeat_probe.py, answers the two
cases the six-rule run does not. Evidence:
docs/evidence/alert-repeat-silence-20261130T221702Z.json. It is explicitly
labelled direct_alertmanager_api_post: true and is not part of the six-rule
lifecycle.

The drill temporarily changed repeat_interval from 1h to 15s, created a silence
that expired after 5s, posted a warning alert through the v2 API, and observed:

| Check | Result |
| --- | --- |
| Alert suppressed while silence active | yes |
| First delivery after silence expiry | 22:16:32.266 |
| Second delivery (repeat) | 22:16:52.268 |
| Repeat deliveries observed | 2 |
| Resolved notification delivered | yes |
| Temporary repeat interval loaded | yes (15s) |
| Config restored byte-for-byte | yes |
| Running repeat interval restored | yes (1h) |

The 20-second gap is the group_interval plus the reduced repeat interval, not
an assertion that the production 1h interval fires every hour. The config was
restored and the running Alertmanager config was checked after reload. A
production repeat interval is still only as trustworthy as the deployed config;
this drill proves the mechanism, not a one-hour wall-clock wait.

## Reproduce

With the Compose stack running and the receiver reachable:

```powershell
& backend\.venv\Scripts\python.exe scripts\alerting_e2e.py
```

The script is deterministic and writes timestamped JSON under `docs/evidence/`.
It never prints or writes Alertmanager credentials. The receiver is a local
test double, not a production pager; wire the same routes to the operator's
paging/email integration and keep the silence/acknowledgement procedure.
