import { CopyButton, Badge, ErrorState, LoadingRows, PageHead, Panel } from "../components/ui";
import { useResource } from "../lib/hooks";
import type { ConfigView, HealthView } from "../lib/types";
import { titleCase } from "../lib/format";
import { Icon } from "../components/Icon";

function valueOf(value: unknown): string {
  if (typeof value === "boolean") return value ? "enabled" : "disabled";
  if (value === null || value === undefined) return "—";
  return String(value);
}

function ConfigSection({ title, data, subtitle }: { title: string; data: Record<string, unknown>; subtitle?: string }) {
  return (
    <Panel title={title} subtitle={subtitle}>
      <dl className="kv">
        {Object.entries(data).map(([key, value]) => (
          <div key={key} style={{ display: "contents" }}>
            <dt>{titleCase(key)}</dt><dd className="mono">{valueOf(value)}</dd>
          </div>
        ))}
      </dl>
    </Panel>
  );
}

const CURL = `curl -s http://localhost:8000/v1/chat/completions \\
  -H "Authorization: Bearer $SHG_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"hello"}]}'`;

export function ConfigPage() {
  const config = useResource<ConfigView>("/api/admin/config", 30000);
  const health = useResource<HealthView>("/api/admin/health", 15000);

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Runtime"
        title="Policy, made inspectable."
        description="The live configuration resolved by this process. Secrets are never returned; provider credentials remain environment-only references."
        actions={<button className="btn" onClick={() => { config.refresh(); health.refresh(); }}><Icon name="refresh" size={14} /> Refresh</button>}
      />

      {config.error && !config.data ? <ErrorState message={config.error} onRetry={config.refresh} /> : null}
      {!config.data ? <LoadingRows rows={6} /> : null}

      {config.data ? (
        <>
          <div className="grid grid-3">
            <ConfigSection title="Application" data={config.data.app} subtitle="Build identity" />
            <ConfigSection title="Routing" data={config.data.routing} subtitle="Retry envelope" />
            <ConfigSection title="Breaker" data={config.data.breaker} subtitle="Failure isolation" />
          </div>
          <div className="grid grid-3 mt-3">
            <ConfigSection title="Cache" data={config.data.cache} subtitle="Prompt response cache" />
            <ConfigSection title="Queue" data={config.data.queue} subtitle="Deferred delivery" />
            <Panel title="Feature flags" subtitle="Capabilities enabled in this build">
              <dl className="kv">
                {Object.entries(config.data.features).map(([key, value]) => (
                  <div key={key} style={{ display: "contents" }}><dt>{titleCase(key)}</dt><dd><Badge tone={value ? "success" : "muted"}>{value ? "on" : "off"}</Badge></dd></div>
                ))}
              </dl>
            </Panel>
          </div>

          <div className="grid grid-2 mt-3">
            <Panel title="Public models" subtitle="Accepted model identifiers">
              <div className="row wrap">
                {config.data.models.map((model) => <span className="badge accent" key={model}>{model}</span>)}
              </div>
              <div className="divider" />
              <div className="panel-title" style={{ marginBottom: 8 }}>Quick start</div>
              <div style={{ position: "relative" }}>
                <pre className="code">{CURL}</pre>
                <div style={{ position: "absolute", right: 8, top: 8 }}><CopyButton text={CURL} /></div>
              </div>
              <div className="faint small mt-2">Set <span className="mono">SHG_API_KEY</span> to a key created for your tenant. Response headers expose routing and attempt counts.</div>
            </Panel>

            <Panel title="Dependency health" subtitle={health.data ? `Generated ${new Date(health.data.generated_at).toLocaleTimeString()}` : "Checking"}>
              {health.data ? (
                <div className="stack" style={{ gap: 0 }}>
                  {health.data.checks.map((check) => (
                    <div className="row" key={check.name} style={{ padding: "9px 0", borderBottom: "1px solid var(--line)" }}>
                      <Badge tone={check.ok ? "success" : "danger"}>{check.ok ? "ok" : "fail"}</Badge>
                      <span className="mono small">{check.name}</span>
                      <span className="spacer" />
                      <span className="faint small">{check.detail}</span>
                    </div>
                  ))}
                </div>
              ) : <LoadingRows rows={3} />}
              <div className="grid grid-2 mt-3">
                <div><div className="faint small">Providers</div><div className="mono mt-2">{health.data?.providers ?? "—"}</div></div>
                <div><div className="faint small">Version</div><div className="mono mt-2">{health.data?.version ?? "—"}</div></div>
              </div>
            </Panel>
          </div>
        </>
      ) : null}
    </div>
  );
}
