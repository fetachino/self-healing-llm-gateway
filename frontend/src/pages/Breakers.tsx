import { useEffect, useState } from "react";
import { useResource } from "../lib/hooks";
import type { BreakersView, ChaosSpec, ChaosView, Provider } from "../lib/types";
import { apiPost, chaosDelete, chaosGet, chaosPost, getChaosKey, setChaosKey } from "../lib/api";
import { fmtTime, titleCase } from "../lib/format";
import { Badge, Empty, ErrorState, LoadingRows, PageHead, Panel, Toast } from "../components/ui";
import { Icon } from "../components/Icon";

const MODES = ["server_error", "timeout", "rate_limit", "unavailable", "slow", "connection_error"];

export function BreakersPage() {
  const breakers = useResource<BreakersView>("/api/admin/breakers", 5000);
  const chaos = useResource<ChaosView>("/api/admin/chaos", 7000);
  const providers = useResource<{ providers: Provider[] }>("/api/admin/providers", 30000);
  const [chaosKey, setChaosKeyValue] = useState(getChaosKey());
  const [form, setForm] = useState({ provider: "", mode: "server_error", rate: 1, latency_ms: 250, duration_seconds: 30 });
  const [toast, setToast] = useState<{ message: string; tone: "success" | "error" } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!form.provider && providers.data?.providers.length) {
      setForm((previous) => ({ ...previous, provider: providers.data!.providers[0].name }));
    }
  }, [providers.data, form.provider]);

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(timer);
  }, [toast]);

  const active: Record<string, ChaosSpec> = chaos.data?.active ?? {};

  async function inject() {
    setBusy(true);
    try {
      setChaosKey(chaosKey);
      await chaosPost({
        provider: form.provider, mode: form.mode, rate: Number(form.rate),
        latency_ms: Number(form.latency_ms), duration_seconds: Number(form.duration_seconds),
      });
      setToast({ message: `Fault armed for ${form.provider}`, tone: "success" });
      chaos.refresh();
    } catch (error) {
      setToast({ message: error instanceof Error ? error.message : "Injection failed", tone: "error" });
    } finally {
      setBusy(false);
    }
  }

  async function clear(provider: string) {
    try {
      setChaosKey(chaosKey);
      await chaosDelete(provider);
      setToast({ message: `Faults cleared for ${provider}`, tone: "success" });
      chaos.refresh();
    } catch (error) {
      setToast({ message: error instanceof Error ? error.message : "Could not clear fault", tone: "error" });
    }
  }

  async function reset(provider: string) {
    try {
      await apiPost(`/api/admin/breakers/${encodeURIComponent(provider)}/reset`);
      setToast({ message: `Breaker reset for ${provider}`, tone: "success" });
      breakers.refresh();
    } catch (error) {
      setToast({ message: error instanceof Error ? error.message : "Reset failed", tone: "error" });
    }
  }

  async function verifyChaosKey() {
    setChaosKey(chaosKey);
    try {
      await chaosGet();
      setToast({ message: "Chaos key accepted", tone: "success" });
    } catch {
      setToast({ message: "Chaos key rejected", tone: "error" });
    }
  }

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Resilience"
        title="Fail fast. Probe carefully."
        description="Breaker state is shared through Redis, so every worker sees the same open, half-open and closed decisions. Fault injection here is real and scoped to the control plane."
        actions={<button className="btn" onClick={() => { breakers.refresh(); chaos.refresh(); }}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      {breakers.error && !breakers.data ? <ErrorState message={breakers.error} onRetry={breakers.refresh} /> : null}
      {!breakers.data ? <LoadingRows rows={4} /> : null}

      {breakers.data ? (
        <div className="grid grid-3">
          {Object.entries(breakers.data.breakers).map(([name, breaker]) => (
            <Panel key={name} title={name} subtitle={`State: ${titleCase(breaker.state)}`} action={<Badge tone={breaker.state}>{breaker.state}</Badge>}>
              <dl className="kv">
                <dt>Rolling error rate</dt><dd className="mono">{breaker.health?.error_rate != null ? `${(breaker.health.error_rate * 100).toFixed(1)}%` : "—"} <span className="faint">/ {(100 * (breaker.error_rate_threshold ?? 0)).toFixed(0)}% threshold</span></dd>
                <dt>p95 latency</dt><dd className="mono">{breaker.health?.p95_ms != null ? `${breaker.health.p95_ms.toFixed(0)} ms` : "—"} <span className="faint">/ {breaker.latency_p95_threshold_ms ? `${breaker.latency_p95_threshold_ms.toFixed(0)} ms threshold` : "latency gate off"}</span></dd>
                <dt>Rolling samples</dt><dd className="mono">{breaker.health?.sample_count ?? 0} <span className="faint">/ {breaker.min_observations ?? 0} min{breaker.health?.sufficient_samples ? "" : " · insufficient"}</span></dd>
                <dt>Open reason</dt><dd className="mono">{breaker.open_reason ?? "—"}</dd>
                <dt>Last probe</dt><dd className="mono">{breaker.last_probe_result ?? "—"} <span className="faint">{breaker.probe_successes ?? 0}/{breaker.required_probes ?? 0} required</span></dd>
                <dt>Cooldown</dt><dd className="mono">{breaker.state === "open" && breaker.cooldown_remaining_ms ? `${(breaker.cooldown_remaining_ms / 1000).toFixed(1)} s left` : breaker.state === "open" && breaker.cooldown_ms ? `${(breaker.cooldown_ms / 1000).toFixed(1)} s` : "—"}</dd>
                <dt>Escalations</dt><dd className="mono">{breaker.escalations ?? 0}</dd>
              </dl>
              {breaker.opened_error_rate != null || breaker.opened_p95_ms != null ? (
                <div className="callout mt-2">Opened at {(100 * (breaker.opened_error_rate ?? 0)).toFixed(1)}% errors · p95 {(breaker.opened_p95_ms ?? 0).toFixed(0)} ms · {breaker.opened_samples ?? 0} samples.</div>
              ) : null}
              <button className="btn btn-sm mt-3" onClick={() => void reset(name)}><Icon name="reset" size={12} /> Reset breaker</button>
            </Panel>
          ))}
        </div>
      ) : null}

      <div className="grid grid-2 mt-3">
        <Panel title="State transitions" subtitle="Newest first">
          {breakers.data?.transitions.length ? (
            <div className="timeline">
              {breakers.data.transitions.map((transition, index) => (
                <div className={`tl-item ${transition.to === "closed" ? "accent" : ""}`} key={`${transition.created_at}-${index}`}>
                  <div className="tl-title"><span className="mono">{transition.provider}</span> <span className="faint">·</span> {transition.from} → <span className={transition.to === "open" ? "danger" : "accent"}>{transition.to}</span></div>
                  <div className="tl-meta">{transition.reason} · {fmtTime(transition.created_at)}{transition.request_id ? ` · ${transition.request_id.slice(0, 8)}` : ""}</div>
                </div>
              ))}
            </div>
          ) : <Empty title="No transitions recorded" message="Breakers have not opened or recovered on this gateway yet." icon="breakers" />}
        </Panel>

        <Panel title="Chaos lab" subtitle="Fault injection through the protected control plane">
          <div className="callout warn">Injected faults are visible to clients and recorded with a chaos flag. Keep this scoped and time-boxed.</div>
          <div className="field-row mt-3">
            <div className="field" style={{ minWidth: 220, flex: 1 }}>
              <label htmlFor="chaos-key">Chaos key</label>
              <input id="chaos-key" className="input" type="password" value={chaosKey} placeholder="X-Chaos-Key" onChange={(event) => setChaosKeyValue(event.target.value)} />
            </div>
            <button className="btn" onClick={() => void verifyChaosKey()}>Verify</button>
          </div>
          <div className="divider" />
          <div className="field-row">
            <div className="field" style={{ flex: 1 }}>
              <label htmlFor="chaos-provider">Provider</label>
              <select id="chaos-provider" className="select" value={form.provider} onChange={(event) => setForm({ ...form, provider: event.target.value })}>
                {(providers.data?.providers ?? []).map((provider) => <option key={provider.name} value={provider.name}>{provider.name}</option>)}
              </select>
            </div>
            <div className="field" style={{ flex: 1 }}>
              <label htmlFor="chaos-mode">Mode</label>
              <select id="chaos-mode" className="select" value={form.mode} onChange={(event) => setForm({ ...form, mode: event.target.value })}>
                {MODES.map((mode) => <option key={mode} value={mode}>{titleCase(mode)}</option>)}
              </select>
            </div>
          </div>
          <div className="field-row mt-3">
            <div className="field"><label htmlFor="chaos-rate">Rate</label><input id="chaos-rate" className="input" type="number" min={0} max={1} step={0.1} value={form.rate} onChange={(event) => setForm({ ...form, rate: Number(event.target.value) })} /></div>
            <div className="field"><label htmlFor="chaos-latency">Latency ms</label><input id="chaos-latency" className="input" type="number" min={0} value={form.latency_ms} onChange={(event) => setForm({ ...form, latency_ms: Number(event.target.value) })} /></div>
            <div className="field"><label htmlFor="chaos-duration">Duration s</label><input id="chaos-duration" className="input" type="number" min={1} value={form.duration_seconds} onChange={(event) => setForm({ ...form, duration_seconds: Number(event.target.value) })} /></div>
            <button className="btn btn-primary" disabled={busy || !form.provider} onClick={() => void inject()}><Icon name="play" size={13} /> Inject</button>
          </div>
          <div className="divider" />
          <div className="panel-title" style={{ marginBottom: 8 }}>Active faults</div>
          {Object.keys(active).length ? Object.entries(active).map(([name, spec]) => (
            <div className="row" key={name} style={{ padding: "6px 0" }}>
              <Badge tone="warn">{titleCase(spec.mode)}</Badge>
              <span className="mono small">{name}</span>
              <span className="faint small">rate {spec.rate}</span>
              <div className="spacer" />
              <button className="btn btn-sm btn-danger" onClick={() => void clear(name)}><Icon name="trash" size={12} /> Clear</button>
            </div>
          )) : <div className="faint small">No active fault injections.</div>}
        </Panel>
      </div>

      {toast ? <Toast message={toast.message} tone={toast.tone} /> : null}
    </div>
  );
}
