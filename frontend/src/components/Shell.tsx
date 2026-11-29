import type { ReactNode } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { Icon, type IconName } from "./Icon";
import { useNow, useResource } from "../lib/hooks";
import type { HealthView } from "../lib/types";

const GROUPS: { label: string; items: { to: string; label: string; icon: IconName; end?: boolean }[] }[] = [
  {
    label: "Monitor",
    items: [
      { to: "/", label: "Overview", icon: "overview", end: true },
      { to: "/requests", label: "Requests", icon: "requests" },
      { to: "/providers", label: "Providers", icon: "providers" },
      { to: "/breakers", label: "Breakers", icon: "breakers" },
      { to: "/queue", label: "Queue", icon: "queue" },
    ],
  },
  {
    label: "Analyze",
    items: [
      { to: "/costs", label: "Costs", icon: "costs" },
      { to: "/errors", label: "Errors", icon: "errors" },
    ],
  },
  {
    label: "Operate",
    items: [
      { to: "/playground", label: "Playground", icon: "playground" },
      { to: "/config", label: "Configuration", icon: "config" },
      { to: "/audit", label: "Audit log", icon: "audit" },
    ],
  },
];

const TITLES: Record<string, string> = {
  "/": "Operations overview",
  "/requests": "Request ledger",
  "/providers": "Provider fleet",
  "/breakers": "Circuit breakers",
  "/queue": "Deferred queue",
  "/costs": "Cost accounting",
  "/errors": "Failure analysis",
  "/playground": "Request playground",
  "/config": "Gateway configuration",
  "/audit": "Operator audit",
};

export function Shell({ children, onDisconnect }: { children: ReactNode; onDisconnect: () => void }) {
  const location = useLocation();
  const now = useNow(1000);
  const health = useResource<HealthView>("/api/admin/health", 15000);
  const base = "/" + location.pathname.split("/")[1];
  const title = location.pathname.startsWith("/requests/") ? "Request trace" : (TITLES[location.pathname] ?? TITLES[base] ?? "Gateway control");
  const healthy = health.data?.status === "ok";

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">SH</div>
          <div className="brand-text">
            <div className="brand-name">Self-Healing</div>
            <div className="brand-sub">LLM Gateway</div>
          </div>
        </div>
        <nav className="nav" aria-label="Primary">
          {GROUPS.map((group) => (
            <div key={group.label}>
              <div className="nav-label">{group.label}</div>
              {group.items.map((item) => (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.end}
                  className={({ isActive }) => `nav-link ${isActive ? "active" : ""}`}
                >
                  <Icon name={item.icon} />
                  <span className="label">{item.label}</span>
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="sidebar-foot">
          <div className="env-row">
            <span className="row" style={{ gap: 6 }}>
              <span className="pulse-dot" style={{ background: healthy ? "var(--accent)" : "var(--amber)" }} />
              {health.data ? (healthy ? "All systems nominal" : "Degraded") : health.error ? "Unreachable" : "Connecting…"}
            </span>
            <span className="env-tag">v{health.data?.version ?? "1.0.1"}</span>
          </div>
          <div className="env-row" style={{ marginTop: 9 }}>
            <span>{health.data?.providers ?? "—"} providers</span>
            <span>{health.data?.tenants ?? "—"} tenants</span>
          </div>
          <button className="btn btn-ghost btn-sm" style={{ marginTop: 10, width: "100%", justifyContent: "flex-start", paddingLeft: 2 }} onClick={onDisconnect}>
            <Icon name="disconnect" size={13} /> Disconnect
          </button>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div>
            <div className="topbar-title">{title}</div>
            <div className="topbar-crumb">gateway / {location.pathname === "/" ? "overview" : location.pathname.replace(/^\//, "")}</div>
          </div>
          <div className="spacer" />
          <div className="topbar-meta">
            <span className="clock">{now.toLocaleTimeString([], { hour12: false })}</span>
            <span className="live-pill"><span className="pulse-dot" /> Live</span>
          </div>
        </header>
        <main className="content">{children}</main>
      </div>
    </div>
  );
}
