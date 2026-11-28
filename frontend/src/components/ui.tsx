import type { ReactNode } from "react";
import { Icon, type IconName } from "./Icon";

export function PageHead({ eyebrow, title, description, actions }: {
  eyebrow?: string; title: string; description?: string; actions?: ReactNode;
}) {
  return (
    <div className="page-head fade-in">
      <div>
        {eyebrow ? <div className="eyebrow">{eyebrow}</div> : null}
        <h1>{title}</h1>
        {description ? <p>{description}</p> : null}
      </div>
      {actions ? <div className="page-actions">{actions}</div> : null}
    </div>
  );
}

export function Panel({ title, subtitle, action, children, flush, footer, className }: {
  title?: string; subtitle?: string; action?: ReactNode; children: ReactNode;
  flush?: boolean; footer?: ReactNode; className?: string;
}) {
  return (
    <section className={`panel ${className ?? ""}`}>
      {title ? (
        <header className="panel-head">
          <div>
            <div className="panel-title">{title}</div>
            {subtitle ? <div className="panel-sub">{subtitle}</div> : null}
          </div>
          <div className="spacer" />
          {action}
        </header>
      ) : null}
      <div className={`panel-body ${flush ? "flush" : ""}`}>{children}</div>
      {footer ? <footer className="panel-foot">{footer}</footer> : null}
    </section>
  );
}

export function Stat({ label, value, foot, tone, icon }: {
  label: string; value: ReactNode; foot?: ReactNode; tone?: "accent" | "warn" | "danger" | "info"; icon?: IconName;
}) {
  return (
    <div className="panel stat">
      <div className="stat-label">
        {icon ? <Icon name={icon} size={12} /> : null}
        {label}
      </div>
      <div className={`stat-value ${tone ?? ""}`}>{value}</div>
      {foot ? <div className="stat-foot">{foot}</div> : null}
    </div>
  );
}

const toneMap: Record<string, string> = {
  success: "success", healthy: "success", closed: "success", running: "success", ok: "success",
  degraded: "warn", recovering: "warn", half_open: "warn", warning: "warn", queued: "warn", pending: "warn",
  error: "danger", unhealthy: "danger", open: "danger", dead: "danger", failed: "danger", cancelled: "danger",
  cache_hit: "info", streamed: "info", deferred: "info",
};

export function Badge({ children, tone, dot = true }: { children: ReactNode; tone?: string; dot?: boolean }) {
  const cls = tone ? (toneMap[tone] ?? tone) : "";
  return <span className={`badge ${cls} ${dot ? "" : "no-dot"}`}>{children}</span>;
}

export function Empty({ title, message, icon = "terminal" }: { title: string; message?: string; icon?: IconName }) {
  return (
    <div className="state">
      <div className="state-icon"><Icon name={icon} /></div>
      <h3>{title}</h3>
      {message ? <p>{message}</p> : null}
    </div>
  );
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="state">
      <div className="state-icon" style={{ color: "var(--red)" }}><Icon name="alert" /></div>
      <h3>Could not load this view</h3>
      <p>{message}</p>
      {onRetry ? <button className="btn btn-sm mt-2" onClick={onRetry}><Icon name="refresh" size={13} /> Retry</button> : null}
    </div>
  );
}

export function Skeleton({ height = 14, width = "100%" }: { height?: number; width?: string | number }) {
  return <div className="skeleton" style={{ height, width }} />;
}

export function LoadingRows({ rows = 5 }: { rows?: number }) {
  return (
    <div style={{ padding: 18, display: "flex", flexDirection: "column", gap: 14 }}>
      {Array.from({ length: rows }).map((_, index) => (
        <Skeleton key={index} height={12} width={`${70 + ((index * 13) % 28)}%`} />
      ))}
    </div>
  );
}

export function Meter({ value, tone }: { value: number; tone?: "warn" | "danger" }) {
  const bounded = Math.max(0, Math.min(100, value));
  return (
    <div className="meter" role="progressbar" aria-valuenow={Math.round(bounded)} aria-valuemin={0} aria-valuemax={100}>
      <span className={tone ?? ""} style={{ width: `${bounded}%` }} />
    </div>
  );
}

export function Spinner() {
  return <span className="spinner" aria-label="Loading" />;
}

export function Toast({ message, tone }: { message: string; tone: "success" | "error" }) {
  return (
    <div className={`toast ${tone}`} role="status">
      <Icon name={tone === "success" ? "check" : "alert"} size={14} />
      {message}
    </div>
  );
}

export function CopyButton({ text }: { text: string }) {
  return (
    <button
      className="btn btn-sm btn-ghost btn-icon"
      title="Copy"
      onClick={() => { void navigator.clipboard.writeText(text); }}
    >
      <Icon name="copy" size={13} />
    </button>
  );
}
