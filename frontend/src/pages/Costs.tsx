import { useState } from "react";
import { useResource } from "../lib/hooks";
import type { Costs } from "../lib/types";
import { fmtCompact, fmtUsd } from "../lib/format";
import { ErrorState, LoadingRows, PageHead, Panel, Stat } from "../components/ui";
import { CostByModelChart, ProviderBars } from "../components/charts";
import { Icon } from "../components/Icon";

const WINDOWS = [60, 240, 1440, 10080];

export function CostsPage() {
  const [windowMinutes, setWindowMinutes] = useState(1440);
  const costs = useResource<Costs>(`/api/admin/costs?window_minutes=${windowMinutes}`, 15000);
  const data = costs.data;
  const totals = data?.totals;
  const sourceTotal = totals ? totals.provider_reported_usd + totals.gateway_estimated_usd + totals.unavailable_pricing_usd : 0;

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="FinOps"
        title="Know what every token costs."
        description="Gateway-side estimates, provider-reported costs, and unavailable pricing are kept distinct. This is operational accounting, not an invoice."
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
          <div className="grid grid-4">
            <Stat label="Estimated cost" value={fmtUsd(totals.estimated_cost_usd, 4)} foot={`${totals.requests.toLocaleString()} live requests`} icon="costs" />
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
