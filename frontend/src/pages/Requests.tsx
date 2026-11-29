import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useResource } from "../lib/hooks";
import type { Provider, RequestItem } from "../lib/types";
import { fmtMs, fmtTime, fmtUsd, shortId } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel } from "../components/ui";
import { Icon } from "../components/Icon";

const PAGE_SIZE = 25;

export function RequestsPage() {
  const [urlParams] = useSearchParams();
  const [status, setStatus] = useState("");
  const [provider, setProvider] = useState("");
  const [source, setSource] = useState("");
  const [search, setSearch] = useState("");
  const [tenant, setTenant] = useState(urlParams.get("tenant_id") ?? "");
  const [feature, setFeature] = useState(urlParams.get("feature") ?? "");
  const [requestClass, setRequestClass] = useState(urlParams.get("request_class") ?? "");
  const [offset, setOffset] = useState(0);

  const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
  if (status) params.set("status", status);
  if (provider) params.set("provider", provider);
  if (source) params.set("source", source);
  if (search.trim()) params.set("search", search.trim());
  if (tenant.trim()) params.set("tenant_id", tenant.trim());
  if (feature.trim()) params.set("feature", feature.trim());
  if (requestClass.trim()) params.set("request_class", requestClass.trim());
  const path = `/api/admin/requests?${params.toString()}`;
  const requests = useResource<{ total: number; items: RequestItem[] }>(path, 5000);
  const providers = useResource<{ providers: Provider[] }>("/api/admin/providers", 30000);

  const resetPage = () => setOffset(0);

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Ledger"
        title="Every attempt, accounted for."
        description="A durable record of each gateway request: routing path, retries, failovers, cache usage, token counts and cost provenance."
        actions={<button className="btn" onClick={requests.refresh}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      <Panel flush>
        <div className="toolbar">
          <div className="field" style={{ minWidth: 210 }}>
            <label htmlFor="q">Request ID</label>
            <input id="q" className="input" placeholder="Search by prefix" value={search} onChange={(event) => { setSearch(event.target.value); resetPage(); }} />
          </div>
          <div className="field">
            <label htmlFor="status">Status</label>
            <select id="status" className="select" value={status} onChange={(event) => { setStatus(event.target.value); resetPage(); }}>
              <option value="">Any</option><option value="success">Success</option><option value="error">Error</option>
            </select>
          </div>
          <div className="field">
            <label htmlFor="provider">Provider</label>
            <select id="provider" className="select" value={provider} onChange={(event) => { setProvider(event.target.value); resetPage(); }}>
              <option value="">Any</option>
              {(providers.data?.providers ?? []).map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
            </select>
          </div>
          <div className="field">
            <label htmlFor="source">Source</label>
            <select id="source" className="select" value={source} onChange={(event) => { setSource(event.target.value); resetPage(); }}>
              <option value="">Any</option><option value="live">Live</option><option value="seed">Seed</option>
            </select>
          </div>
          <div className="field" style={{ minWidth: 130 }}>
            <label htmlFor="feature">Feature</label>
            <input id="feature" className="input" placeholder="All" value={feature} onChange={(event) => { setFeature(event.target.value); resetPage(); }} />
          </div>
          <div className="field" style={{ minWidth: 140 }}>
            <label htmlFor="request-class">Class</label>
            <input id="request-class" className="input" placeholder="All" value={requestClass} onChange={(event) => { setRequestClass(event.target.value); resetPage(); }} />
          </div>
          <div className="field" style={{ minWidth: 150 }}>
            <label htmlFor="tenant">Tenant ID</label>
            <input id="tenant" className="input" placeholder="All" value={tenant} onChange={(event) => { setTenant(event.target.value); resetPage(); }} />
          </div>
          <div className="spacer" />
          <span className="faint small mono">{requests.data ? `${requests.data.total.toLocaleString()} rows` : "…"}</span>
        </div>

        {requests.error && !requests.data ? <ErrorState message={requests.error} onRetry={requests.refresh} /> : null}
        {!requests.data ? <LoadingRows rows={7} /> : null}
        {requests.data && requests.data.items.length === 0 ? <Empty title="No matching requests" message="Adjust the filters or send traffic through the gateway." icon="requests" /> : null}
        {requests.data && requests.data.items.length > 0 ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Request</th><th>Status</th><th>Attribution</th><th>Provider / model</th><th>Route</th><th className="num">Latency</th><th className="num">Tokens</th><th className="num">Cost</th><th>Source</th><th>Started</th></tr></thead>
              <tbody>
                {requests.data.items.map((item) => (
                  <tr key={item.id} className="clickable">
                    <td className="mono"><Link to={`/requests/${item.id}`}>{shortId(item.id)}</Link></td>
                    <td>
                      <Badge tone={item.status === "success" ? "success" : "error"}>{item.status}</Badge>
                      {item.cache_hit ? <span style={{ marginLeft: 5 }}><Badge tone="cache_hit">cache</Badge></span> : null}
                    </td>
                    <td title={item.routing_reason ?? undefined}><div className="mono small">{item.feature ?? "default"}</div><div className="faint small">{item.request_class ?? "default"}</div></td>
                    <td><div className="mono small">{item.provider ?? "—"}</div><div className="faint small">{item.model}</div></td>
                    <td className="small muted">{item.routing_outcome}{item.failover_count ? <span className="warn"> · {item.failover_count} failover</span> : null}</td>
                    <td className="num">{fmtMs(item.latency_ms)}</td>
                    <td className="num">{item.total_tokens?.toLocaleString() ?? "—"}</td>
                    <td className="num">{fmtUsd(item.billable_cost_usd ?? item.cost_usd, 6)}</td>
                    <td><Badge tone={item.source === "seed" ? "muted" : "accent"}>{item.source}</Badge></td>
                    <td className="mono faint">{fmtTime(item.started_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}

        <div className="panel-foot row">
          <span>Showing {requests.data?.items.length ?? 0} of {requests.data?.total.toLocaleString() ?? 0}</span>
          <div className="spacer" />
          <button className="btn btn-sm" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</button>
          <button className="btn btn-sm" disabled={!requests.data || offset + PAGE_SIZE >= requests.data.total} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</button>
        </div>
      </Panel>
    </div>
  );
}
