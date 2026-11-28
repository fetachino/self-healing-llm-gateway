import { useState } from "react";
import { Link } from "react-router-dom";
import { useResource } from "../lib/hooks";
import type { ErrorsView } from "../lib/types";
import { fmtMs, fmtTime, shortId, titleCase } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel } from "../components/ui";
import { ErrorBars } from "../components/charts";
import { Icon } from "../components/Icon";

export function ErrorsPage() {
  const [windowMinutes, setWindowMinutes] = useState(1440);
  const errors = useResource<ErrorsView>(`/api/admin/errors?window_minutes=${windowMinutes}`, 10000);
  const groups = [...(errors.data?.groups ?? [])].sort((a, b) => b.count - a.count);

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Diagnostics"
        title="Failures have a shape."
        description="Errors grouped by class and provider, with the most recent terminal failures. Retryable classes are attempted before a request is ever surfaced as an error."
        actions={<>
          <select className="select" style={{ width: 150 }} value={windowMinutes} onChange={(event) => setWindowMinutes(Number(event.target.value))} aria-label="Error window">
            <option value={60}>Last hour</option><option value={240}>Last 4 hours</option><option value={1440}>Last 24 hours</option><option value={10080}>Last 7 days</option>
          </select>
          <button className="btn" onClick={errors.refresh}><Icon name="refresh" size={14} /> Refresh</button>
        </>}
      />

      {errors.error && !errors.data ? <ErrorState message={errors.error} onRetry={errors.refresh} /> : null}
      {!errors.data ? <LoadingRows rows={5} /> : null}

      {errors.data ? (
        <>
          <div className="grid grid-2">
            <Panel title="Errors by class" subtitle="Across all providers in window">
              {groups.length ? <ErrorBars groups={groups} /> : <Empty title="No terminal errors" message="Nothing failed in this window. Failovers and retries are not counted as errors." icon="check" />}
            </Panel>
            <Panel title="Breakdown" subtitle="Class × provider" flush>
              {groups.length ? (
                <div className="table-wrap">
                  <table className="table">
                    <thead><tr><th>Class</th><th>Provider</th><th className="num">Count</th></tr></thead>
                    <tbody>{groups.map((group) => (
                      <tr key={`${group.error_class}-${group.provider}`}>
                        <td><Badge tone="danger">{titleCase(group.error_class)}</Badge></td>
                        <td className="mono">{group.provider}</td>
                        <td className="num">{group.count.toLocaleString()}</td>
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
              ) : <Empty title="Nothing to aggregate" message="No failures in this window." icon="errors" />}
            </Panel>
          </div>

          <Panel className="mt-3" title="Recent failures" subtitle="Latest terminal errors, newest first" flush>
            {errors.data.recent.length ? (
              <div className="table-wrap">
                <table className="table">
                  <thead><tr><th>Request</th><th>Class</th><th>Provider</th><th>Model</th><th>Message</th><th className="num">Latency</th><th className="num">Retries</th><th>Time</th></tr></thead>
                  <tbody>{errors.data.recent.map((row) => (
                    <tr key={row.id}>
                      <td className="mono"><Link to={`/requests/${row.id}`}>{shortId(row.id)}</Link></td>
                      <td><Badge tone="danger">{titleCase(row.error_class)}</Badge></td>
                      <td className="mono">{row.provider ?? "—"}</td>
                      <td>{row.public_model}</td>
                      <td className="small muted" style={{ maxWidth: 380 }}><span className="truncate" title={row.error_message}>{row.error_message || "—"}</span></td>
                      <td className="num">{fmtMs(row.latency_ms)}</td>
                      <td className="num">{row.retry_count} / {row.failover_count} fo</td>
                      <td className="mono faint">{fmtTime(row.started_at)}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            ) : <Empty title="No recent failures" message="The gateway has not surfaced a terminal error recently." icon="check" />}
          </Panel>
        </>
      ) : null}
    </div>
  );
}
