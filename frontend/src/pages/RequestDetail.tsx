import { Link, useParams } from "react-router-dom";
import { useResource } from "../lib/hooks";
import type { RequestDetail } from "../lib/types";
import { fmtDateTime, fmtMs, fmtTime, fmtUsd, pct } from "../lib/format";
import { Badge, ErrorState, LoadingRows, PageHead, Panel } from "../components/ui";
import { Icon } from "../components/Icon";

export function RequestDetailPage() {
  const { id } = useParams();
  const detail = useResource<RequestDetail>(`/api/admin/requests/${id}`, 0);

  if (detail.error) return <ErrorState message={detail.error} onRetry={detail.refresh} />;
  if (!detail.data) return <LoadingRows rows={6} />;

  const request = detail.data.request;
  const events = detail.data.events;
  const attempts = request.attempt_ledger ?? [];

  return (
    <div className="fade-in">
      <Link to="/requests" className="btn btn-ghost btn-sm" style={{ marginBottom: 12, paddingLeft: 0 }}><Icon name="back" size={13} /> Request ledger</Link>
      <PageHead
        eyebrow={`Request · ${request.id}`}
        title={request.status === "success" ? "Served successfully." : request.status === "error" ? "Request failed." : "Request in flight."}
        description={`${request.public_model} routed to ${request.provider ?? "no provider"} · ${fmtMs(request.latency_ms)} · ${(request.billable_tokens ?? request.total_tokens ?? 0).toLocaleString()} tokens`}
        actions={<Badge tone={request.status === "success" ? "success" : "error"}>{request.status}</Badge>}
      />

      <div className="grid grid-3">
        <Panel title="Request" subtitle="Core routing record">
          <dl className="kv">
            <dt>Request ID</dt><dd className="mono">{request.id}</dd>
            <dt>Public model</dt><dd>{request.public_model}</dd>
            <dt>Upstream model</dt><dd className="mono">{request.model}</dd>
            <dt>Provider</dt><dd className="mono">{request.provider ?? "—"}</dd>
            <dt>Route outcome</dt><dd>{request.routing_outcome}</dd>
            <dt>Feature</dt><dd className="mono">{request.feature ?? "default"}</dd>
            <dt>Request class</dt><dd className="mono">{request.request_class ?? "default"}</dd>
            <dt>Selection reason</dt><dd className="mono small">{request.routing_reason ?? "—"}</dd>
            <dt>Attempts</dt><dd>{request.retry_count + 1} · {request.failover_count} failovers</dd>
            <dt>Cache</dt><dd>{request.cache_hit ? "Hit" : "Miss / bypass"}</dd>
            <dt>Streamed</dt><dd>{request.streamed ? "Yes" : "No"}</dd>
            <dt>Deferred</dt><dd>{request.deferred ? "Yes" : "No"}</dd>
            <dt>Source</dt><dd><Badge tone={request.source === "seed" ? "muted" : "accent"}>{request.source}</Badge></dd>
          </dl>
        </Panel>

        <Panel title="Timing & tokens" subtitle="Measured at the gateway">
          <dl className="kv">
            <dt>Started</dt><dd>{fmtDateTime(request.started_at)}</dd>
            <dt>Completed</dt><dd>{request.completed_at ? fmtDateTime(request.completed_at) : "—"}</dd>
            <dt>Latency</dt><dd className="mono">{fmtMs(request.latency_ms)}</dd>
            <dt>Input tokens</dt><dd className="mono">{request.input_tokens?.toLocaleString() ?? "—"}</dd>
            <dt>Output tokens</dt><dd className="mono">{request.output_tokens?.toLocaleString() ?? "—"}</dd>
            <dt>Total tokens</dt><dd className="mono">{request.total_tokens?.toLocaleString() ?? "—"}</dd>
            <dt>Cached input</dt><dd className="mono">{request.cached_input_tokens?.toLocaleString() ?? "—"}</dd>
            <dt>Usage basis</dt><dd>{request.usage_estimated ? "Estimated" : "Provider reported"}</dd>
            <dt>Winning call</dt><dd className="mono">{fmtUsd(request.cost_usd, 6)} <span className="faint">({request.cost_source}{request.pricing_version ? ` · ${request.pricing_version}` : ""})</span></dd>
            {request.retry_cost_usd || request.retry_provider || request.retry?.providers?.length ? (
              <>
                <dt>Retry calls</dt><dd className="mono">{request.retry_provider ?? request.retry?.providers?.join(", ") ?? "multiple"} · {request.retry_total_tokens?.toLocaleString() ?? 0} tokens</dd>
                <dt>Retry cost</dt><dd className="mono">{fmtUsd(request.retry_cost_usd, 6)} <span className="faint">(gateway estimate)</span></dd>
              </>
            ) : null}
            {request.hedge_provider ? (
              <>
                <dt>Hedge call</dt><dd className="mono">{request.hedge_provider} · {request.hedge_outcome ?? "unknown"}</dd>
                <dt>Hedge tokens</dt><dd className="mono">{request.hedge_total_tokens?.toLocaleString() ?? 0}</dd>
                <dt>Hedge cost</dt><dd className="mono">{fmtUsd(request.hedge_cost_usd ?? 0, 6)} <span className="faint">({request.hedge_cost_source ?? "unavailable"})</span></dd>
              </>
            ) : null}
            <dt>Billable total</dt><dd className="mono">{fmtUsd(request.billable_cost_usd ?? request.cost_usd, 6)} · {(request.billable_tokens ?? request.total_tokens ?? 0).toLocaleString()} tokens</dd>
            <dt>Request hash</dt><dd className="mono small">{request.request_hash ?? "—"}</dd>
          </dl>
        </Panel>

        <Panel title="Request preview" subtitle="Redacted prompt content">
          <pre className="code" style={{ maxHeight: 320 }}>{request.request_preview || "No preview stored."}</pre>
        </Panel>
      </div>

      <Panel className="mt-3" title="Attempt accounting" subtitle="One row per upstream call, including failed and cancelled legs" flush>
        {attempts.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>#</th><th>Provider / model</th><th>Outcome</th><th>Hedge</th><th className="num">Input</th><th className="num">Cached</th><th className="num">Output</th><th className="num">Cost</th><th>Source</th></tr></thead>
              <tbody>
                {attempts.map((attempt) => (
                  <tr key={attempt.id}>
                    <td className="mono faint">{attempt.attempt}</td>
                    <td><div className="mono small">{attempt.provider}</div><div className="faint small">{attempt.model ?? "—"}</div></td>
                    <td><Badge tone={attempt.outcome === "success" ? "success" : attempt.outcome === "cancelled" ? "warn" : "error"}>{attempt.outcome}</Badge>{attempt.error_class ? <span className="faint small"> · {attempt.error_class}</span> : null}</td>
                    <td>{attempt.is_hedge ? <Badge tone="warn">hedge</Badge> : <span className="faint">—</span>}</td>
                    <td className="num">{attempt.tokens.input.toLocaleString()}</td>
                    <td className="num">{attempt.tokens.cached_input.toLocaleString()}</td>
                    <td className="num">{attempt.tokens.output.toLocaleString()}</td>
                    <td className="num">{fmtUsd(attempt.cost.usd, 6)}</td>
                    <td className="small">{attempt.cost.source}{attempt.cost.pricing_version ? <span className="faint"> · {attempt.cost.pricing_version}</span> : null}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <div className="panel-body muted small">No per-attempt accounting row was recorded for this request.</div>}
      </Panel>

      <Panel className="mt-3" title="Attempt trace" subtitle="Ordered routing events, retries and breaker interactions" flush>
        {events.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>#</th><th>Provider</th><th>Outcome</th><th>Class</th><th>Hedge</th><th className="num">Latency</th><th>Chaos</th><th>Detail</th><th>Time</th></tr></thead>
              <tbody>
                {events.map((event) => (
                  <tr key={event.seq}>
                    <td className="mono faint">{event.seq}</td>
                    <td className="mono">{event.provider ?? "—"}</td>
                    <td><Badge tone={event.outcome === "success" ? "success" : "error"}>{event.outcome}</Badge></td>
                    <td className="mono small">{event.error_class ?? "—"}</td>
                    <td>{event.is_hedge ? <Badge tone="warn">hedge</Badge> : <span className="faint">—</span>}</td>
                    <td className="num">{fmtMs(event.latency_ms)}</td>
                    <td>{event.chaos ? <Badge tone="warn">injected</Badge> : <span className="faint">—</span>}</td>
                    <td className="small muted" style={{ maxWidth: 360 }}><span className="truncate" title={JSON.stringify(event.detail)}>{event.detail ? JSON.stringify(event.detail) : "—"}</span></td>
                    <td className="mono faint">{fmtTime(event.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <div className="panel-body muted small">No routing events were recorded for this request.</div>}
      </Panel>

      <div className="grid grid-2 mt-3">
        <Panel title="Response preview" subtitle="Redacted completion content">
          <pre className="code" style={{ maxHeight: 260 }}>{request.response_preview || "No preview stored."}</pre>
        </Panel>
        <Panel title="Error" subtitle="Present when the request failed">
          {request.error_message ? <><Badge tone="danger">{request.error_class}</Badge><pre className="code mt-2">{request.error_message}</pre></> : <div className="muted small">This request completed without an error.</div>}
          <div className="callout mt-3">Success within budget: {request.status === "success" ? pct(1) : pct(0)} · retries are bounded and jittered.</div>
        </Panel>
      </div>
    </div>
  );
}
