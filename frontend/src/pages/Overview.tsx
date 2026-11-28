import { Link } from "react-router-dom";
import { useResource } from "../lib/hooks";
import type { Overview, Provider, RequestItem, Timeseries } from "../lib/types";
import { fmtCompact, fmtMs, fmtTime, fmtUsd, pct, shortId } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel, Stat } from "../components/ui";
import { LatencyChart, ProviderBars, TrafficChart } from "../components/charts";
import { Icon } from "../components/Icon";

export function OverviewPage() {
  const overview = useResource<Overview>("/api/admin/overview?window_minutes=60", 5000);
  const series = useResource<Timeseries>("/api/admin/timeseries?window_minutes=60&bucket_seconds=60", 5000);
  const providers = useResource<{ providers: Provider[] }>("/api/admin/providers", 10000);
  const recent = useResource<{ total: number; items: RequestItem[] }>("/api/admin/requests?limit=6", 5000);

  const data = overview.data;
  const refreshAll = () => { overview.refresh(); series.refresh(); providers.refresh(); recent.refresh(); };
  const fleet = (providers.data?.providers ?? []).slice().sort((a, b) => a.priority - b.priority);
  const providerRows = Object.entries(data?.providers ?? {}).map(([provider, values]) => ({ provider, ...values }));

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Live operations"
        title="Routing that recovers itself."
        description="One OpenAI-compatible endpoint across a ranked provider fleet, with automatic failover, breaker recovery, caching, and cost accounting."
        actions={<button className="btn" onClick={refreshAll}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      {overview.error && !data ? <ErrorState message={overview.error} onRetry={overview.refresh} /> : null}

      <div className="grid grid-4">
        <Stat
          label="Requests · 60 min"
          value={data ? fmtCompact(data.totals.requests) : "—"}
          foot={data ? <><strong>{pct(data.totals.success_rate)}</strong> success · {fmtCompact(data.totals.retries)} retries</> : "Loading window…"}
          icon="activity"
        />
        <Stat
          label="Failovers"
          value={data ? fmtCompact(data.totals.failovers) : "—"}
          foot={data ? <>{fmtCompact(data.totals.errors)} terminal errors · {data.totals.in_flight_or_other} in flight</> : "—"}
          tone={data && data.totals.errors > 0 ? "warn" : undefined}
          icon="breakers"
        />
        <Stat
          label="p95 latency"
          value={data ? fmtMs(data.latency.p95_ms) : "—"}
          foot={data ? <>p50 <strong>{fmtMs(data.latency.p50_ms)}</strong> · max {fmtMs(data.latency.max_ms)}</> : "—"}
          icon="clock"
        />
        <Stat
          label="Estimated spend"
          value={data ? fmtUsd(data.totals.estimated_cost_usd, 3) : "—"}
          foot={data ? <><strong>{pct(data.totals.cache_hit_rate)}</strong> cache hit · saved {fmtUsd(data.totals.estimated_savings_usd, 3)}</> : "—"}
          icon="costs"
        />
      </div>

      <div className="grid grid-2 mt-3">
        <Panel
          title="Request volume"
          subtitle="Live traffic only · seeded demo rows excluded"
          action={<Badge tone="accent">60 min</Badge>}
        >
          {series.data ? <TrafficChart series={series.data.series} /> : <LoadingRows rows={3} />}
        </Panel>

        <Panel title="Provider fleet" subtitle="Ranked routing order" action={<Link className="btn btn-sm" to="/providers">Open fleet <Icon name="chevron" size={12} /></Link>}>
          {fleet.length ? (
            <div className="stack" style={{ gap: 0 }}>
              {fleet.map((provider) => (
                <div key={provider.name} className="row" style={{ padding: "10px 0", borderBottom: "1px solid var(--line)" }}>
                  <span className="mono faint" style={{ width: 18 }}>{provider.priority}</span>
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontSize: 12.5, fontWeight: 550 }}>{provider.name}</div>
                    <div className="faint mono" style={{ fontSize: 10.5 }}>{provider.model}</div>
                  </div>
                  <div className="spacer" />
                  <span className="mono muted small">{provider.health.ewma_latency_ms ? fmtMs(provider.health.ewma_latency_ms) : "—"}</span>
                  <Badge tone={provider.breaker.state === "closed" ? (provider.health.status === "healthy" ? "success" : "warn") : "danger"}>
                    {provider.breaker.state === "closed" ? provider.health.status : provider.breaker.state}
                  </Badge>
                </div>
              ))}
            </div>
          ) : <LoadingRows rows={3} />}
        </Panel>
      </div>

      <div className="grid grid-2 mt-3">
        <Panel title="Latency" subtitle="p95 per minute">
          {series.data ? <LatencyChart series={series.data.series} /> : <LoadingRows rows={3} />}
        </Panel>
        <Panel title="Traffic by provider" subtitle="Requests and estimated spend in the window">
          {providerRows.length ? <ProviderBars items={providerRows} /> : <Empty title="No live traffic yet" message="Send a completion through the gateway to populate this view." icon="activity" />}
        </Panel>
      </div>

      <Panel
        className="mt-3"
        title="Recent requests"
        subtitle="Newest first"
        action={<Link className="btn btn-sm" to="/requests">View ledger <Icon name="chevron" size={12} /></Link>}
        flush
      >
        {recent.data?.items.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Request</th><th>Status</th><th>Provider</th><th>Model</th><th className="num">Latency</th><th className="num">Tokens</th><th className="num">Cost</th><th>Time</th></tr></thead>
              <tbody>
                {recent.data.items.map((item) => (
                  <tr key={item.id} className="clickable">
                    <td className="mono"><Link to={`/requests/${item.id}`}>{shortId(item.id)}</Link></td>
                    <td><Badge tone={item.status === "success" ? "success" : "error"}>{item.status}</Badge></td>
                    <td className="mono">{item.provider ?? "—"}</td>
                    <td>{item.public_model}</td>
                    <td className="num">{fmtMs(item.latency_ms)}</td>
                    <td className="num">{item.total_tokens?.toLocaleString() ?? "—"}</td>
                    <td className="num">{fmtUsd(item.cost_usd, 6)}</td>
                    <td className="mono faint">{fmtTime(item.started_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <Empty title="No requests recorded" message="The ledger is empty for this gateway." icon="requests" />}
        {data?.seed_rows.requests ? (
          <div className="panel-foot">Seed source: {data.seed_rows.requests} synthetic history rows exist for illustration and are excluded from live totals.</div>
        ) : null}
      </Panel>
    </div>
  );
}
