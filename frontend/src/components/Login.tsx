import { useState } from "react";
import { setAdminKey } from "../lib/api";
import { Icon } from "./Icon";

export function Login({ onConnect }: { onConnect: () => void }) {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function connect(event: React.FormEvent) {
    event.preventDefault();
    if (!key.trim()) {
      setError("Enter the admin key configured on the gateway.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const response = await fetch("/api/admin/health", { headers: { "X-Admin-Key": key.trim() } });
      if (!response.ok) {
        setError(response.status === 401 ? "That admin key was rejected by the gateway." : `Gateway returned ${response.status}.`);
        return;
      }
      setAdminKey(key.trim());
      onConnect();
    } catch {
      setError("Could not reach the gateway. Check that the API is running.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <section className="login-left">
        <div>
          <div className="brand" style={{ padding: 0 }}>
            <div className="brand-mark">SH</div>
            <div className="brand-text"><div className="brand-name">Self-Healing</div><div className="brand-sub">LLM Gateway</div></div>
          </div>
          <div style={{ marginTop: 76 }}>
            <div className="eyebrow">Control plane</div>
            <h1>Every request<br />finds <em>a way.</em></h1>
            <p className="login-lede">
              Observability and control for a gateway that reroutes around provider failures,
              cools down unhealthy upstreams, and recovers automatically when they return.
            </p>
            <div className="route-map" aria-hidden="true">
              <div className="route-line"><span className="node" /><span className="txt">client</span><span className="leader" /></div>
              <div className="route-line"><span className="node" /><span className="txt">/v1/chat/completions</span><span className="leader" /></div>
              <div className="route-line"><span className="node" /><span className="txt">primary route</span><span className="leader" /></div>
              <div className="route-line"><span className="node alt" /><span className="txt">failover route</span><span className="leader" /></div>
              <div className="route-line"><span className="node alt" /><span className="txt">half-open probe</span><span className="leader" /></div>
            </div>
            <div className="login-badges">
              <span className="badge success">OpenAI-compatible</span>
              <span className="badge">Ordered failover</span>
              <span className="badge">Budgets &amp; cache</span>
            </div>
          </div>
        </div>
        <div className="login-foot">Self-hosted · Prometheus metrics · Postgres + Redis</div>
      </section>

      <section className="login-right">
        <div className="login-card">
          <div className="eyebrow">Admin access</div>
          <h2 style={{ fontSize: 24, letterSpacing: "-0.03em", margin: "0 0 6px" }}>Connect to the console</h2>
          <p className="muted small" style={{ marginTop: 0, marginBottom: 24 }}>
            The console reads operator APIs directly. Your key stays in this browser session.
          </p>
          <form onSubmit={connect}>
            <div className="field">
              <label htmlFor="admin-key">Admin API key</label>
              <input
                id="admin-key" className="input" type="password" autoComplete="off" spellCheck={false}
                placeholder="X-Admin-Key" value={key} onChange={(event) => setKey(event.target.value)}
                aria-invalid={Boolean(error)}
              />
            </div>
            {error ? <div className="error-banner" style={{ marginTop: 12 }}><Icon name="alert" size={14} />{error}</div> : null}
            <button className="btn btn-primary" style={{ width: "100%", marginTop: 18, padding: "10px 14px" }} disabled={busy}>
              {busy ? <span className="spinner" /> : <Icon name="key" size={14} />}
              {busy ? "Verifying…" : "Open control plane"}
            </button>
          </form>
          <div className="callout mt-4">
            Use the value of <span className="mono">SHG_ADMIN_API_KEY</span> from the gateway environment.
          </div>
          <div className="login-foot mt-4" style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <Icon name="shield" size={13} /> Operator-only surface. Requests are audit logged.
          </div>
        </div>
      </section>
    </div>
  );
}
