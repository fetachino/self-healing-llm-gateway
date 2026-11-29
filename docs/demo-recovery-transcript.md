# Recovery drill transcript

Narration and on-screen events from the interactive v1.2.0 recovery drill. The recording opens on the live operations overview, uses a visible pointer and real dashboard clicks, and ends on the recovered homepage. Timestamps are offsets in the published video.

## [00:00] Healthy gateway at the operations overview

This is the gateway operations overview. Requests are flowing across a ranked provider fleet, every breaker is closed, and all providers are healthy. It shows fleet health, routing order, request volume and recent traffic in one place.

## [00:13] Controlled failure crosses the threshold

I inject a hundred percent server errors on the primary. Every request fails over to the secondary while the health window records the failures. The error rate crosses the threshold, and the breaker opens automatically. The primary is removed only after enough evidence accumulates.

## [00:28] Failover keeps requests available

The open breaker removes the primary from the candidate list. Traffic continues on the secondary, and the ledger attributes each successful failover. The client still receives one normal completion.

## [00:39] Cooldown, then a single probe

I clear the fault and wait out the cooldown. The breaker admits one probe. The probe succeeds, but the breaker stays half open because two successful probes are required. This is the recovery gate, not a blind close.

## [00:52] Successful probe closes the breaker

The second probe succeeds, so the breaker closes. Traffic returns to the primary, which is preferred again.

## [00:59] The ledger preserves attribution

The request trace preserves request class, serving provider, routing reason, and the failed primary attempt before the secondary success. Attribution survives retries and failover.

## [01:09] Metrics and Grafana evidence

Prometheus and Grafana expose the same request, failure, failover and latency signals from the live drill. The metrics match the recovery timeline.

## [01:18] Normal service restored

That is the recovery loop: healthy traffic, a visible failure, automatic failover, controlled probes, and verified return to normal service. Availability was preserved.

## Evidence

The recorder collected live breaker, health and request snapshots while the video was running. They are saved in `docs/demo-recovery-evidence.json`; no values in this transcript are illustrative.

## Visible dashboard interactions

- 00:01 — Refresh overview
- 00:03 — Scroll overview to lower panels
- 00:05 — Return overview to top
- 00:11 — Open Breakers
- 00:28 — Open Requests ledger
- 00:32 — Scroll the request ledger to the lower rows
- 00:35 — Return the request ledger to its filters
- 00:39 — Open Breakers
- 00:42 — Scroll breakers through the full card grid
- 00:45 — Return breakers to the probe controls
- 00:59 — Open Requests
- 01:01 — Filter to secondary provider
- 01:03 — Drill into failover request
- 01:04 — Scroll the request trace to the attempt details
- 01:06 — Return the request trace to the top
- 01:10 — Open Grafana time range
- 01:11 — Set Grafana window to one hour
- 01:12 — Scroll Grafana through the full dashboard
- 01:14 — Return Grafana to the KPI row
- 01:19 — Refresh recovered overview
- 01:20 — Scroll the recovered overview to the lower panels
- 01:22 — Return the recovered overview to the KPI header
