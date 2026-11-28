import { useEffect, useState } from "react";
import { chatCompletion, getApiKey, setApiKey } from "../lib/api";
import { useResource } from "../lib/hooks";
import type { ConfigView } from "../lib/types";
import { fmtMs } from "../lib/format";
import { Badge, Empty, PageHead, Panel } from "../components/ui";
import { Icon } from "../components/Icon";

interface Result {
  content: string;
  raw: string;
  latencyMs: number;
  requestId: string | null;
  provider: string | null;
  attempts: string | null;
  model: string;
  at: string;
}

const EXAMPLES = [
  "Explain circuit breaker half-open probing to a new engineer.",
  "Summarize the operational risks of a single-provider LLM integration.",
  "Write a short incident update for a provider timeout spike.",
];

function extractContent(data: unknown): string {
  if (data && typeof data === "object" && "choices" in data) {
    const choices = (data as { choices?: { message?: { content?: string } }[] }).choices;
    return choices?.[0]?.message?.content ?? "";
  }
  return "";
}

export function PlaygroundPage() {
  const config = useResource<ConfigView>("/api/admin/config", 60000);
  const [apiKey, setApiKeyValue] = useState(getApiKey());
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState(EXAMPLES[0]);
  const [temperature, setTemperature] = useState(0.7);
  const [maxTokens, setMaxTokens] = useState(320);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [history, setHistory] = useState<Result[]>([]);
  const [showRaw, setShowRaw] = useState(false);

  useEffect(() => {
    if (!model && config.data?.models.length) setModel(config.data.models[0]);
  }, [config.data, model]);

  async function send() {
    if (!apiKey.trim()) { setError("Enter a gateway API key first."); return; }
    if (!prompt.trim()) { setError("Enter a prompt."); return; }
    setBusy(true);
    setError(null);
    setApiKey(apiKey.trim());
    try {
      const response = await chatCompletion({
        model,
        messages: [{ role: "user", content: prompt.trim() }],
        temperature,
        max_tokens: maxTokens,
      });
      const entry: Result = {
        content: extractContent(response.data),
        raw: JSON.stringify(response.data, null, 2),
        latencyMs: response.latencyMs,
        requestId: response.requestId,
        provider: response.provider,
        attempts: response.attempts,
        model,
        at: new Date().toLocaleTimeString(),
      };
      setResult(entry);
      setHistory((previous) => [entry, ...previous].slice(0, 8));
      setShowRaw(false);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="fade-in">
      <PageHead
        eyebrow="Live request"
        title="Exercise the real routing path."
        description="This sends an actual completion through the gateway with your tenant key, so retries, failover, caching and cost accounting all apply."
      />

      <div className="grid grid-2">
        <Panel title="Compose" subtitle="OpenAI-compatible chat completion">
          <div className="field">
            <label htmlFor="api-key">Gateway API key</label>
            <input id="api-key" className="input" type="password" autoComplete="off" value={apiKey} placeholder="shg_live_…" onChange={(event) => setApiKeyValue(event.target.value)} />
            <span className="faint small">Kept in this browser session. Never written to the bundle.</span>
          </div>
          <div className="field-row mt-3">
            <div className="field" style={{ flex: 1, minWidth: 200 }}>
              <label htmlFor="model">Model</label>
              <select id="model" className="select" value={model} onChange={(event) => setModel(event.target.value)}>
                {(config.data?.models ?? ["smart-chat"]).map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </div>
            <div className="field"><label htmlFor="temp">Temperature</label><input id="temp" className="input" type="number" min={0} max={2} step={0.1} value={temperature} onChange={(event) => setTemperature(Number(event.target.value))} /></div>
            <div className="field"><label htmlFor="max">Max tokens</label><input id="max" className="input" type="number" min={16} max={4096} value={maxTokens} onChange={(event) => setMaxTokens(Number(event.target.value))} /></div>
          </div>
          <div className="field mt-3">
            <label htmlFor="prompt">User message</label>
            <textarea id="prompt" className="textarea" value={prompt} onChange={(event) => setPrompt(event.target.value)} rows={5} />
          </div>
          <div className="row wrap mt-2">
            {EXAMPLES.map((example) => <button key={example} className="btn btn-sm btn-ghost" onClick={() => setPrompt(example)}>{example.slice(0, 26)}…</button>)}
          </div>
          {error ? <div className="error-banner mt-3"><Icon name="alert" size={14} />{error}</div> : null}
          <button className="btn btn-primary mt-3" disabled={busy} onClick={() => void send()} style={{ minWidth: 130 }}>
            {busy ? <span className="spinner" /> : <Icon name="play" size={13} />} {busy ? "Routing…" : "Send request"}
          </button>
          <div className="callout mt-3">Requests are recorded in the gateway ledger. Prompt and response previews are redacted before storage.</div>
        </Panel>

        <Panel
          title="Response"
          subtitle={result ? `${result.provider ?? "unknown provider"} · ${fmtMs(result.latencyMs)}` : "Awaiting a request"}
          action={result ? <button className="btn btn-sm" onClick={() => setShowRaw((value) => !value)}><Icon name="terminal" size={12} /> {showRaw ? "Rendered" : "Raw"}</button> : undefined}
        >
          {result ? (
            <>
              <div className="row wrap small">
                <Badge tone="success">200 OK</Badge>
                {result.provider ? <Badge tone="info">{result.provider}</Badge> : null}
                {result.attempts ? <Badge tone="muted" dot={false}>{result.attempts} attempt(s)</Badge> : null}
                {result.requestId ? <span className="mono faint" style={{ fontSize: 10.5 }}>{result.requestId}</span> : null}
              </div>
              {showRaw ? <pre className="code mt-3" style={{ maxHeight: 420 }}>{result.raw}</pre> : (
                <div className="mt-3" style={{ fontSize: 13.5, lineHeight: 1.7, whiteSpace: "pre-wrap", color: "var(--text)" }}>{result.content || "The provider returned no text content."}</div>
              )}
              <div className="panel-foot" style={{ margin: "16px -18px -18px", padding: "10px 18px" }}>Model {result.model} · completed at {result.at}</div>
            </>
          ) : <Empty title="No response yet" message="Compose a message and send it through the gateway to see the routed completion here." icon="playground" />}
        </Panel>
      </div>

      <Panel className="mt-3" title="Session history" subtitle="Last eight completions in this tab" flush>
        {history.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Time</th><th>Model</th><th>Provider</th><th className="num">Latency</th><th>Content</th></tr></thead>
              <tbody>{history.map((entry, index) => (
                <tr key={`${entry.at}-${index}`}>
                  <td className="mono faint">{entry.at}</td>
                  <td>{entry.model}</td>
                  <td className="mono">{entry.provider ?? "—"}</td>
                  <td className="num">{fmtMs(entry.latencyMs)}</td>
                  <td className="small muted" style={{ maxWidth: 520 }}><span className="truncate">{entry.content.slice(0, 140)}</span></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        ) : <Empty title="No requests in this session" message="Your playground calls will be listed here." icon="terminal" />}
      </Panel>
    </div>
  );
}
