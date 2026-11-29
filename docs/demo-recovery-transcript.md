# Recovery drill transcript

Narration and on-screen events from the ~90-second v1.1.0 recovery drill. Timestamps are offsets in the published video.

## [00:00] Healthy preferred path

This is the one-minute recovery drill for the self-healing gateway. The mock primary is the preferred provider, the breaker is closed, and interactive requests route to it.

## [00:09] Controlled failure crosses the threshold

I now inject a hundred percent server errors on the primary. Each interactive request fails over to the secondary, while the rolling health window records the primary failures. Watch the error rate cross the fifty percent threshold and the breaker open with the reason error rate threshold.

## [00:25] Failover keeps requests available

Traffic continues. The open breaker removes the primary from the candidate list, so every request succeeds on the secondary. Availability is preserved, and the client still receives one normal completion.

## [00:37] Cooldown, then a single probe

The fault is cleared and the cooldown elapses. The breaker now admits one probe request. The first probe succeeds, but the breaker stays half open because two successful probes are required. This is the recovery gate, not a blind close.

## [00:51] Successful probe closes the breaker

The second probe succeeds. The breaker closes, its probe counter resets, and the stale health window is cleared. New traffic returns to the primary, which is again the preferred provider.

## [01:02] The ledger preserves attribution

The request ledger shows the drill feature, the interactive class, the serving provider, the routing reason and the attempt trace. Attribution survives retries and failover, so the cost and volume records explain exactly what happened.

## [01:17] Metrics and Grafana evidence

Prometheus and Grafana expose the same request, failure, failover and latency signals. That is the recovery drill: a real threshold crossing, a real open breaker, controlled probes, a verified close, and traffic returning to the preferred provider.

## Evidence

The recorder collected live breaker, health and request snapshots while the video was running. They are saved in `docs/demo-recovery-evidence.json`; no values in this transcript are illustrative.
