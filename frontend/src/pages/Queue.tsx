import { useState } from "react";
import { useResource } from "../lib/hooks";
import type { QueueView } from "../lib/types";
import { apiPost } from "../lib/api";
import { fmtDateTime, fmtTime, shortId } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel, Stat, Toast } from "../components/ui";
import { Icon } from "../components/Icon";

const STATES = ["", "pending", "running", "succeeded", "dead", "cancelled"];

export function QueuePage() {
  const [state, setState] = useState("");
  const path = `/api/admin/queue${state ? `?state=${state}` : ""}`;
  const queue = useResource<QueueView>(path, 4000);
  const [toast, setToast] = useState<{ message: string; tone: "success" | "error" } | null>(null);

  async function retry(id: string) {
    try {
      await apiPost(`/api/admin/queue/${id}/retry`);
      setToast({ message: "Job returned to the pending queue", tone: "success" });
      queue.refresh();
    } catch (error) {
      setToast({ message: error instanceof Error ? error.message : "Retry failed", tone: "error" });
    }
  }

  const depth = queue.data?.depth ?? {};

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Durability"
        title="When capacity is scarce, work waits."
        description="Deferred requests are persisted in Postgres, claimed with SKIP LOCKED, retried with jittered backoff, and dead-lettered after the attempt budget is spent."
        actions={<button className="btn" onClick={queue.refresh}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      <div className="grid grid-4">
        <Stat label="Pending" value={depth.pending ?? 0} foot="Ready to be claimed" icon="queue" />
        <Stat label="Running" value={depth.running ?? 0} foot="Currently executing" icon="activity" />
        <Stat label="Succeeded" value={depth.succeeded ?? 0} foot="Delivered completions" icon="check" />
        <Stat label="Dead" value={depth.dead ?? 0} foot="Attempt budget exhausted" tone={depth.dead ? "danger" : undefined} icon="errors" />
      </div>

      <Panel className="mt-3" flush>
        <div className="toolbar">
          <span className="row small"><span className={queue.data?.worker_running ? "accent" : "danger"}>●</span> Worker {queue.data?.worker_running ? "running" : "stopped"}</span>
          <div className="spacer" />
          <div className="tabs" style={{ border: 0, padding: 0 }}>
            {STATES.map((value) => (
              <button key={value || "all"} className={`tab ${state === value ? "active" : ""}`} onClick={() => setState(value)}>{value ? value[0].toUpperCase() + value.slice(1) : "All"}</button>
            ))}
          </div>
        </div>
        {queue.error && !queue.data ? <ErrorState message={queue.error} onRetry={queue.refresh} /> : null}
        {!queue.data ? <LoadingRows rows={5} /> : null}
        {queue.data && queue.data.items.length === 0 ? <Empty title="Queue is empty" message="Deferred requests will appear here when clients opt into asynchronous delivery." icon="queue" /> : null}
        {queue.data && queue.data.items.length > 0 ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Job</th><th>State</th><th className="num">Attempts</th><th>Created</th><th>Next attempt</th><th>Last error</th><th>Request</th><th></th></tr></thead>
              <tbody>
                {queue.data.items.map((job) => (
                  <tr key={job.id}>
                    <td className="mono">{shortId(job.id)}</td>
                    <td><Badge tone={job.state}>{job.state}</Badge></td>
                    <td className="num">{job.attempts} / {job.max_attempts}</td>
                    <td className="mono faint">{fmtTime(job.created_at)}</td>
                    <td className="mono faint">{fmtDateTime(job.next_attempt_at)}</td>
                    <td className="small muted" style={{ maxWidth: 260 }}><span className="truncate" title={job.last_error ?? ""}>{job.last_error ?? "—"}</span></td>
                    <td className="mono faint">{shortId(job.request_id)}</td>
                    <td style={{ textAlign: "right" }}>
                      {job.state === "dead" || job.state === "cancelled" ? (
                        <button className="btn btn-sm" onClick={() => void retry(job.id)}><Icon name="reset" size={12} /> Retry</button>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </Panel>

      <div className="panel mt-3"><div className="panel-body small muted row wrap">
        <span><Badge tone="info" dot={false}>Claim</Badge> FOR UPDATE SKIP LOCKED</span>
        <span><Badge tone="info" dot={false}>Backoff</Badge> exponential with full jitter</span>
        <span><Badge tone="info" dot={false}>Wake</Badge> Redis signal with polling fallback</span>
        <span><Badge tone="info" dot={false}>Idempotency</Badge> per tenant and key</span>
      </div></div>
      {toast ? <Toast message={toast.message} tone={toast.tone} /> : null}
    </div>
  );
}
