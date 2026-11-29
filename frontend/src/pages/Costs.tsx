import { useState } from "react";
import { Link } from "react-router-dom";
import { useResource } from "../lib/hooks";
import type { Costs } from "../lib/types";
import { fmtCompact, fmtUsd } from "../lib/format";
import { ErrorState, LoadingRows, PageHead, Panel, Stat } from "../components/ui";
import { CostByModelChart, ProviderBars } from "../components/charts";
import { Icon } from "../components/Icon";

const WINDOWS = [60, 240, 1440, 10080];

type Filters = { tenant_id: string; feature: string; request_class: string };

function queryString(windowMinutes: number, filters: Filters): string {
  const params = new URLSearchParams({ window_minutes: String(windowMinutes) });
  if (filters.tenant_id) params.set("tenant_id", filters.tenant_id);
  if (filters.feature) params.set("feature", filters.feature);
  if (filters.request_class) params.set("request_class", filters.request_class);
  return params.toString();
}

function requestLink(filters: Filters): string {
  const params = new URLSearchParams();
  if (filters.tenant_id) params.set("tenant_id", filters.tenant_id);
  if (filters.feature) params.set("feature", filters.feature);
  if (filters.request_class) params.set("request_class", filters.request_class);
  return `/requests?${params.toString()}`;
}

export function CostsPage() {
  const [windowMinutes, setWindowMinutes] = useState(1440);
  const [filters, setFilters] = useState<Filters>({ tenant_id: "", feature: "", request_class: "" });
  const [draft, setDraft] = useState<Filters>(filters);
  const costs = useResource<Costs>(`/api/admin/costs?${queryString(windowMinutes, filters)}`, 15000);
  const data = costs.data;
  const totals = data?.totals;
  const sourceTotal = totals ? totals.provider_reported_usd + totals.gateway_estimated_usd + totals.unavailable_pricing_usd : 0;
  const filtered = Boolean(filters.tenant_id || filters.feature || filters.request_class);

  function apply(next: Filters) {
    setDraft(next);
    setFilters(next);
  }

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="FinOps"
        title="Know what every token costs."
        description="Gateway-side estimates, provider-reported costs, and unavailable pricing stay distinct. Break spend down by tenant, feature, request class, provider and model, then drill into the request ledger."
        actions={<>
          <select className="select" style={{ width: 150 }} value={windowMinutes} onChange={(event) => setWindowMinutes(Number(event.target.value))} aria-label="Cost window">
            {WINDOWS.map((value) => <option key={value} value={value}>{value === 60 ? "Last hour" : value === 240 ? "Last 4 hours" : value === 1440 ? "Last 24 hours" : "Last 7 days"}</option>)}
          </select>
          <button className="btn" onClick={costs.refresh}><Icon name="refresh" size={14} /> Refresh</button>
        </>}
      />

      {costs.error && !data ? <ErrorState message={costs.error} onRetry={costs.refresh} /> : null}
      {!data ? <LoadingRows rows={5} /> : null}

      {data && totals ? (
        <>
          <Panel title="Attribution filters" subtitle="Filtering is server-side and tenant-scoped in the ledger">
            <form className="toolbar" onSubmit={(event) => { event.preventDefault(); apply({ ...draft }); }}>
              <div className="field" style={{ minWidth: 190 }}>
                <label htmlFor="cost-tenant">Tenant</label>
                <select id="cost-tenant" className="select" value={draft.tenant_id} onChange={(event) => setDraft({ ...draft, tenant_id: event.target.value })}>
                  <option value="">All tenants</option>
                  {data.tenants.map((tenant) => <option key={tenant.id} value={tenant.id}>{tenant.name}</option>)}
                </select>
              </div>
              <div className="field" style={{ minWidth: 170 }}>
                <label htmlFor="cost-feature">Feature</label>
                <input id="cost-feature" className="input" list="cost-feature-options" placeholder="All features" value={draft.feature} onChange={(event) => setDraft({ ...draft, feature: event.target.value })} />
                <datalist id="cost-feature-options">{data.by_feature.map((row) => <option key={row.feature} value={row.feature} />)}</datalist>
              </div>
              <div className="field" style={{ minWidth: 170 }}>
                <label htmlFor="cost-class">Request class</label>
                <input id="cost-class" className="input" list="cost-class-options" placeholder="All classes" value={draft.request_class} onChange={(event) => setDraft({ ...draft, request_class: event.target.value })} />
                <datalist id="cost-class-options">{data.by_request_class.map((row) => <option key={row.request_class} value={row.request_class} />)}</datalist>
              </div>
              <div className="spacer" />
              {filtered ? <button type="button" className="btn" onClick={() => apply({ tenant_id: "", feature: "", request_class: "" })}>Clear</button> : null}
              <button type="submit" className="btn btn-primary"><Icon name="search" size={13} /> Apply</button>
              <Link className="btn" to={requestLink(filters)}><Icon name="requests" size={13} /> Inspect requests</Link>
            </form>
          </Panel>

          <div className="grid grid-4 mt-3">
            <Stat label="Estimated cost" value={fmtUsd(totals.estimated_cost_usd, 4)} foot={`${totals.billable_requests.toLocaleString()} billable · ${totals.requests.toLocaleString()} total`} icon="costs" />
            <Stat label="Tokens" value={fmtCompact(totals.tokens)} foot="Prompt + completion" icon="activity" />
            <Stat label="Cache savings" value={fmtUsd(totals.cache_savings_usd, 4)} foot="Estimated avoided spend" tone="accent" icon="check" />
            <Stat label="Provider reported" value={fmtUsd(totals.provider_reported_usd, 4)} foot="Direct upstream usage cost" icon="providers" />
          </div>

          <div className="grid grid-2 mt-3">
            <Panel title="Cost by model" subtitle="Top models by estimated cost in window">
              {data.by_model.length ? <CostByModelChart items={data.by_model} /> : <div className="muted small">No live requests in this window.</div>}
            </Panel>
            <Panel title="Cost provenance" subtitle="How the amounts were derived">
              <div className="bars">
                {[
                  ["Provider reported", totals.provider_reported_usd, "accent"],
                  ["Gateway estimate", totals.gateway_estimated_usd, "alt"],
                  ["Pricing unavailable", totals.unavailable_pricing_usd, "warn"],
                ].map(([label, value, tone]) => (
                  <div key={String(label)}>
                    <div className="row small" style={{ justifyContent: "space-between", marginBottom: 5 }}><span className="muted">{label}</span><span className="mono">{fmtUsd(Number(value), 4)}</span></div>
                    <div className="meter"><span className={tone === "warn" ? "danger" : tone === "alt" ? "warn" : ""} style={{ width: `${sourceTotal ? (Number(value) / sourceTotal) * 100 : 0}%` }} /></div>
                  </div>
                ))}
              </div>
              <div className="callout mt-3">{data.note}</div>
            </Panel>
          </div>

          <div className="grid grid-3 mt-3">
            <Panel title="By feature" subtitle="Spend and volume">
              <div className="table-wrap"><table className="table"><thead><tr><th>Feature</th><th className="num">Requests</th><th className="num">Tokens</th><th className="num">Cost</th><th /></tr></thead>
                <tbody>{data.by_feature.map((row) => (
                  <tr key={row.feature}><td className="mono small">{row.feature}</td><td className="num">{row.requests.toLocaleString()}</td><td className="num">{row.tokens.toLocaleString()}</td><td className="num">{fmtUsd(row.cost_usd, 4)}</td>
                    <td><button className="btn btn-sm" onClick={() => apply({ ...filters, feature: row.feature })}>Filter</button></td></tr>
                ))}</tbody></table></div>
            </Panel>
            <Panel title="By request class" subtitle="Routing policy outcomes">
              <div className="table-wrap"><table className="table"><thead><tr><th>Class</th><th className="num">Requests</th><th className="num">Tokens</th><th className="num">Cost</th><th /></tr></thead>
                <tbody>{data.by_request_class.map((row) => (
                  <tr key={row.request_class}><td className="mono small">{row.request_class}</td><td className="num">{row.requests.toLocaleString()}</td><td className="num">{row.tokens.toLocaleString()}</td><td className="num">{fmtUsd(row.cost_usd, 4)}</td>
                    <td><button className="btn btn-sm" onClick={() => apply({ ...filters, request_class: row.request_class })}>Filter</button></td></tr>
                ))}</tbody></table></div>
            </Panel>
            <Panel title="By tenant" subtitle="Isolated tenant attribution">
              <div className="table-wrap"><table className="table"><thead><tr><th>Tenant</th><th className="num">Requests</th><th className="num">Tokens</th><th className="num">Cost</th><th /></tr></thead>
                <tbody>{data.by_tenant.map((row) => {
                  const tenant = data.tenants.find((item) => item.name === row.tenant);
                  return <tr key={row.tenant}><td className="small">{row.tenant}</td><td className="num">{row.requests.toLocaleString()}</td><td className="num">{row.tokens.toLocaleString()}</td><td className="num">{fmtUsd(row.cost_usd, 4)}</td>
                    <td>{tenant ? <button className="btn btn-sm" onClick={() => apply({ ...filters, tenant_id: tenant.id })}>Filter</button> : null}</td></tr>;
                })}</tbody></table></div>
            </Panel>
          </div>

          <div className="grid grid-2 mt-3">
            <Panel title="Spend by provider" subtitle="Requests and estimated cost">
              {data.by_provider.length ? <ProviderBars items={data.by_provider} /> : <div className="muted small">No live traffic.</div>}
            </Panel>
            <Panel title="Model ledger" subtitle="Ranked by cost" flush>
              <div className="table-wrap">
                <table className="table">
                  <thead><tr><th>Model</th><th className="num">Requests</th><th className="num">Tokens</th><th className="num">Cost</th></tr></thead>
                  <tbody>{data.by_model.map((row) => (
                    <tr key={row.model}><td>{row.model}</td><td className="num">{row.requests.toLocaleString()}</td><td className="num">{row.tokens.toLocaleString()}</td><td className="num">{fmtUsd(row.cost_usd, 4)}</td></tr>
                  ))}</tbody>
                </table>
              </div>
            </Panel>
          </div>
        </>
      ) : null}
    </div>
  );
}
