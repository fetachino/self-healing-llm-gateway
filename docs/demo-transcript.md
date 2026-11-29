# Demo walkthrough transcript

**Supplementary material.** This is the extended 5:18.588 dashboard walkthrough, not the primary demo. The primary demonstration is the 86.6-second [recovery drill](demo-recovery-transcript.md).

Narrated walkthrough of the live dashboard. The voice track is synthetic (Microsoft Edge TTS, `en-US-AndrewNeural`); the screen recording is the Compose stack with deterministic mock providers. No paid model API is called, and every cost shown is an estimate.

Video: `docs/demo-walkthrough.mp4` (H.264/AAC, 1280x720, 5:18.588), `docs/demo-walkthrough.webm` (VP9/Opus, 5:18.595). Poster: `docs/demo-poster.jpg`.

| Start | Scene |
| --- | --- |
| [00:00](#scene-01) | 01. Login |
| [00:19](#scene-02) | 02. Overview |
| [00:47](#scene-03) | 03. Requests |
| [01:18](#scene-04) | 04. Providers |
| [01:46](#scene-05) | 05. Breakers |
| [02:16](#scene-06) | 06. Queue |
| [02:50](#scene-07) | 07. Costs |
| [03:19](#scene-08) | 08. Errors |
| [03:43](#scene-09) | 09. Playground |
| [04:09](#scene-10) | 10. Config |
| [04:32](#scene-11) | 11. Audit |
| [04:50](#scene-12) | 12. Grafana |

<a id="scene-01"></a>

## 00:00 - 01. Login

> Welcome to the Self-Healing LLM Gateway: one OpenAI-compatible endpoint in front of a ranked fleet of model deployments. Everything you are about to see is the real control plane. Start by pasting your admin key on the login screen. The key stays in this browser session, and breaker resets and queue retries are audited. Open the control plane.


<a id="scene-02"></a>

## 00:19 - 02. Overview

> This is the operations overview. The top cards summarize the last sixty minutes: request volume, failovers, P ninety-five latency, and estimated spend. Below, request volume and latency are charted per minute, while the provider fleet shows the live routing order, health, and observed latency. A degraded provider moves down the routing order automatically. Use the window and refresh controls to investigate an incident.


<a id="scene-03"></a>

## 00:47 - 03. Requests

> The request ledger is the audit trail. Every gateway call has a durable row with status, chosen provider, routing outcome, latency, tokens, cost, and whether it came from cache or the live path. Filter by request prefix, status, provider, or source. Click any request to open its trace: the public and upstream model, attempts, cache decision, usage basis, and cost provenance, followed by each provider attempt, including injected chaos and failover.


<a id="scene-04"></a>

## 01:18 - 04. Providers

> The provider fleet page explains why traffic went where it did. Each logical deployment shows its priority and weight, success rate, observed and E W M A latency, context window, capabilities like streaming and tools, and breaker failures. Routing walks priority bands first, then weighted random within a band, and advances the candidate list after a retry. A provider that fails repeatedly is isolated until recovery.


<a id="scene-05"></a>

## 01:46 - 05. Breakers

> Circuit breakers are shared through Redis, so every worker sees the same decision. Closed allows traffic, open fails fast, and half-open admits a limited probe batch. Failures are counted in a rolling window; repeated opens escalate the cooldown, and the breaker closes only after the configured number of probe successes. The state-transition log records every change. From here you can reset a breaker manually, or use the chaos lab to inject a controlled failure and watch recovery happen.


<a id="scene-06"></a>

## 02:16 - 06. Queue

> Deferred work uses a durable Postgres queue. A two-oh-two response gives you a job ID; workers claim due jobs with skip locked, so multiple replicas can run safely. Redis wake-ups reduce latency, but polling is the fallback if a signal is lost. Retries use capped exponential backoff with full jitter, not equal jitter. When the attempt budget is exhausted, the job is dead-lettered instead of retried forever. Idempotency is scoped per tenant, and the dashboard exposes pending, running, succeeded, dead, and cancelled jobs.


<a id="scene-07"></a>

## 02:50 - 07. Costs

> Cost accounting keeps gateway estimates separate from provider-reported usage. The cards show billable cost, tokens, cache savings, and provider-reported cost. Cache hits are excluded from billable spend, and the savings figure is the avoided cost. The breakdowns by model, provider, and provenance make it clear whether a number is an estimate, provider-reported, or unavailable because pricing is missing. This is operational accounting, not an invoice.


<a id="scene-08"></a>

## 03:19 - 08. Errors

> Errors are grouped by class and provider. Only terminal failures appear here; retries and successful failovers stay in the request trace, so the error rate is not inflated by self-healing. If a class starts clustering, filter the window, identify the provider or model, and follow the request IDs back to the trace. When the gateway is healthy, this page is intentionally empty.


<a id="scene-09"></a>

## 03:43 - 09. Playground

> The playground sends a real OpenAI-compatible request through the same routing path, not a mock UI. Paste a tenant API key, choose a model, set temperature and max tokens, and write a prompt. The response shows the provider, attempt count, request ID, latency, and the full text. The request immediately appears in the ledger, so you can verify routing, cache, token, and cost behavior end to end.


<a id="scene-10"></a>

## 04:09 - 10. Config

> Configuration shows the policy this process actually resolved: version, environment, retry envelope, breaker thresholds, cache time-to-live, queue limits, worker concurrency, and feature flags. Secrets are never returned. The audit page records operator actions such as breaker resets and queue retries, with actor and timestamp, so changes are attributable.


<a id="scene-11"></a>

## 04:32 - 11. Audit

> This is the operator audit trail. The breaker reset from the breakers page is recorded here with its target and timestamp. Use the filter to find an action, target, or actor. Audit entries survive restarts because they live in Postgres, alongside the request and routing history.


<a id="scene-12"></a>

## 04:50 - 12. Grafana

> For long-term observability, Prometheus scrapes the gateway and Grafana renders the same signals: request rate, error ratio, P ninety-five latency, inflight work, failovers and retries, cache results, queue depth, tokens, and estimated cost. Use the dashboard to spot trends the console's short window would miss. The README has the full setup, API reference, architecture notes, and benchmark methodology.

---

## Production notes

- The demo uses the seeded `mock-fast`, `mock-primary`, and `mock-secondary` deployments. They are deterministic test providers, not hosted models.
- The request ledger, queue, breaker transitions, audit log, and Grafana panels read the same PostgreSQL and Redis state used by the gateway.
- Cost figures are gateway estimates or provider-reported values, not invoices. The mock prices exist only to exercise accounting.
- Rebuild with `backend/.venv/Scripts/python.exe scripts/build_demo_video.py`; regenerate this transcript with `backend/.venv/Scripts/python.exe scripts/make_demo_transcript.py` when narration or scene duration changes.