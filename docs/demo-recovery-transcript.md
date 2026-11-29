# Recovery drill transcript

Narration and on-screen events from the interactive v1.2.0 recovery drill. The recording includes a visible pointer, real dashboard clicks and the live operator views. Timestamps are offsets in the published video.

## [00:00] Healthy preferred path

This is the under-ninety-second recovery drill. The mock primary is the preferred provider, the breaker is closed, and interactive requests route to it.

## [00:08] Controlled failure crosses the threshold

I now inject a hundred percent server errors on the primary. Each interactive request fails over to the secondary, while the rolling health window records the primary failures. Watch the error rate cross the fifty percent threshold and the breaker open with the reason error rate threshold.

## [00:23] Failover keeps requests available

Traffic continues. The open breaker removes the primary from the candidate list, so every request succeeds on the secondary. Availability is preserved, and the client still receives one normal completion.

## [00:34] Cooldown, then a single probe

The fault is cleared and the cooldown elapses. The breaker now admits one probe request. The first probe succeeds, but the breaker stays half open because two successful probes are required. This is the recovery gate, not a blind close.

## [00:48] Successful probe closes the breaker

The second probe succeeds. The breaker closes, its probe counter resets, and the stale health window is cleared. New traffic returns to the primary, which is again the preferred provider.

## [00:58] The ledger preserves attribution

I open the ledger, filter to the drill feature and drill into one request. It shows the interactive class, serving provider, routing reason and attempt trace. Attribution survives retries and failover, so cost and volume records explain what happened.

## [01:13] Metrics and Grafana evidence

Prometheus and Grafana expose the same request, failure, failover and latency signals. That is the recovery drill: a real threshold crossing, a real open breaker, controlled probes, a verified close, and traffic returning to the preferred provider.

## Evidence

The recorder collected live breaker, health and request snapshots while the video was running. They are saved in `docs/demo-recovery-evidence.json`; no values in this transcript are illustrative.

## Visible dashboard interactions

- 00:01 — Refresh live breaker view
- 00:59 — Open Requests
- 01:01 — Drill into recovery request
- 01:16 — Open Grafana time range
- 01:17 — Set Grafana window to one hour
