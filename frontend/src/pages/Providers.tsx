import { useResource } from "../lib/hooks";
import type { Provider } from "../lib/types";
import { fmtMs, fmtUsd, pct } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, Meter, PageHead, Panel } from "../components/ui";
import { Icon } from "../components/Icon";

export function ProvidersPage() {
  const providers = useResource<{ providers: Provider[]; generated_at: string }>("/api/admin/providers", 7000);
  const fleet = (providers.data?.providers ?? []).slice().sort((a, b) => a.priority - b.priority);

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Fleet"
        title="Ordered by trust, not luck."
        description="Logical deployments, their health signals, breaker state, observed latency and pricing. Routing walks this order and rotates after each failover."
        actions={<button className="btn" onClick={providers.refresh}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      {providers.error && !providers.data ? <ErrorState message={providers.error} onRetry={providers.refresh} /> : null}
      {!providers.data ? <LoadingRows rows={5} /> : null}
      {providers.data && fleet.length === 0 ? <Empty title="No providers configured" message="Seed the demo fleet or insert deployments to begin routing." icon="providers" /> : null}

      <div className="grid grid-2">
        {fleet.map((provider) => {
          const successRate = provider.recent.attempts ? provider.recent.successes / provider.recent.attempts : null;
          const breakerTone = provider.breaker.state === "closed" ? (provider.health.status === "healthy" ? "success" : "warn") : "danger";
          return (
            <section className="panel fleet-card" key={provider.name}>
              <div className="fleet-top">
                <span className="mono faint" style={{ fontSize: 11, paddingTop: 3 }}>{String(provider.priority).padStart(2, "0")}</span>
                <div>
                  <div className="fleet-name">{provider.name}</div>
                  <div className="fleet-model">{provider.model}</div>
                </div>
                <div className="spacer" />
                <div className="stack" style={{ alignItems: "flex-end", gap: 5 }}>
                  <Badge tone={breakerTone}>{provider.breaker.state === "closed" ? provider.health.status : provider.breaker.state}</Badge>
                  <Badge tone={provider.adapter_ready ? "info" : "muted"} dot={false}>{provider.adapter_ready ? provider.kind : "adapter unavailable"}</Badge>
                </div>
              </div>

              <div className="fleet-metrics">
                <div className="fleet-metric"><div className="k">Success</div><div className="v">{successRate === null ? "—" : pct(successRate)}</div></div>
                <div className="fleet-metric"><div className="k">Observed avg</div><div className="v">{fmtMs(provider.recent.avg_latency_ms)}</div></div>
                <div className="fleet-metric"><div className="k">EWMA</div><div className="v">{fmtMs(provider.health.ewma_latency_ms ?? 0)}</div></div>
              </div>

              <div>
                <div className="row small faint" style={{ justifyContent: "space-between", marginBottom: 5 }}>
                  <span>Attempts · last hour</span><span className="mono">{provider.recent.attempts.toLocaleString()}</span>
                </div>
                <Meter value={provider.recent.attempts ? (provider.recent.successes / provider.recent.attempts) * 100 : 0} tone={successRate !== null && successRate < 0.9 ? "warn" : undefined} />
              </div>

              <div className="row wrap small">
                <span className="badge no-dot">weight {provider.weight}</span>
                <span className="badge no-dot">{fmtUsd(provider.input_price_per_mtok, 2)} in</span>
                <span className="badge no-dot">{fmtUsd(provider.output_price_per_mtok, 2)} out</span>
                <span className="badge no-dot">{provider.context_window.toLocaleString()} ctx</span>
                {provider.supports_streaming ? <span className="badge no-dot info">streaming</span> : null}
                {provider.supports_tools ? <span className="badge no-dot info">tools</span> : null}
              </div>
              <div className="panel-foot" style={{ margin: "0 -18px -17px", padding: "10px 18px" }}>
                <div className="row">
                  <span>Breaker failures: <span className="mono">{provider.breaker.failures_in_window ?? 0}</span></span>
                  <span className="spacer" />
                  <span className="mono">{provider.health.successes ?? 0} ok / {provider.health.failures ?? 0} failed</span>
                </div>
              </div>
            </section>
          );
        })}
      </div>

      <Panel className="mt-3" title="Routing policy" subtitle="How the ordered fleet is consumed">
        <div className="grid grid-3">
          <div><div className="faint small">Selection</div><div className="small mt-2">Priority order, then weighted shuffle inside a priority tier.</div></div>
          <div><div className="faint small">Failover</div><div className="small mt-2">Each retry advances the candidate index; exhausted candidates are skipped while their breaker is open.</div></div>
          <div><div className="faint small">Recovery</div><div className="small mt-2">After cooldown, limited half-open probes must succeed before the breaker closes.</div></div>
        </div>
      </Panel>
    </div>
  );
}
