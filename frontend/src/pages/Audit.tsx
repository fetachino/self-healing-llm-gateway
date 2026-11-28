import { useState } from "react";
import { useResource } from "../lib/hooks";
import type { AuditView } from "../lib/types";
import { fmtDateTime, shortId, titleCase } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel } from "../components/ui";
import { Icon } from "../components/Icon";

export function AuditPage() {
  const audit = useResource<AuditView>("/api/admin/audit", 10000);
  const [query, setQuery] = useState("");
  const items = (audit.data?.items ?? []).filter((item) =>
    !query || `${item.action} ${item.target} ${item.actor}`.toLowerCase().includes(query.toLowerCase()),
  );

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Governance"
        title="Operator actions leave a trail."
        description="Breaker resets, queue retries and configuration reads performed through the console are attributed and timestamped."
        actions={<button className="btn" onClick={audit.refresh}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      <Panel flush>
        <div className="toolbar">
          <div className="field" style={{ minWidth: 280 }}>
            <label htmlFor="audit-search">Filter</label>
            <input id="audit-search" className="input" placeholder="Action, target or actor" value={query} onChange={(event) => setQuery(event.target.value)} />
          </div>
          <div className="spacer" />
          <span className="faint small mono">{items.length} entries</span>
        </div>
        {audit.error && !audit.data ? <ErrorState message={audit.error} onRetry={audit.refresh} /> : null}
        {!audit.data ? <LoadingRows rows={5} /> : null}
        {audit.data && items.length === 0 ? <Empty title="No audit entries" message="Operator actions will be recorded here." icon="audit" /> : null}
        {items.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Action</th><th>Actor</th><th>Target</th><th>Detail</th><th>When</th></tr></thead>
              <tbody>{items.map((item) => (
                <tr key={item.id}>
                  <td><Badge tone={item.action.startsWith("breaker") ? "warn" : "info"} dot={false}>{titleCase(item.action)}</Badge></td>
                  <td className="mono">{item.actor}</td>
                  <td className="mono">{shortId(item.target)}</td>
                  <td className="small muted" style={{ maxWidth: 420 }}><span className="truncate" title={JSON.stringify(item.detail)}>{Object.keys(item.detail ?? {}).length ? JSON.stringify(item.detail) : "—"}</span></td>
                  <td className="mono faint">{fmtDateTime(item.created_at)}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        ) : null}
      </Panel>
    </div>
  );
}
