import {
  Area, AreaChart, Bar, BarChart, CartesianGrid, Line, LineChart,
  ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { fmtMs, fmtUsd, fmtTime, pct } from "../lib/format";
import type { Point } from "../lib/types";

const ACCENT = "#5eead4";
const RED = "#fb7185";
const AMBER = "#fbbf24";
const BLUE = "#7dd3fc";
const GRID = "#1a222c";

function ChartTip({ active, payload, label }: any) {
  if (!active || !payload?.length) return null;
  return (
    <div className="chart-tooltip">
      <div className="t">{label}</div>
      {payload.map((entry: any) => (
        <div className="r" key={String(entry.dataKey)}>
          <span style={{ color: entry.color }}>{entry.name}</span>
          <b>{typeof entry.value === "number" ? entry.value.toLocaleString() : entry.value}</b>
        </div>
      ))}
    </div>
  );
}

function axis() {
  return { stroke: GRID, tickLine: false, axisLine: false, tick: { fill: "#617085", fontSize: 10 } };
}

export function TrafficChart({ series }: { series: Point[] }) {
  const data = series.map((point) => ({ ...point, label: fmtTime(point.timestamp) }));
  return (
    <div className="chart-wrap">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{ top: 6, right: 4, left: -20, bottom: 0 }}>
          <defs>
            <linearGradient id="fillRequests" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={ACCENT} stopOpacity={0.28} />
              <stop offset="100%" stopColor={ACCENT} stopOpacity={0} />
            </linearGradient>
            <linearGradient id="fillErrors" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={RED} stopOpacity={0.22} />
              <stop offset="100%" stopColor={RED} stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid stroke={GRID} strokeDasharray="2 4" vertical={false} />
          <XAxis dataKey="label" minTickGap={44} {...axis()} />
          <YAxis allowDecimals={false} width={48} {...axis()} />
          <Tooltip content={<ChartTip />} cursor={{ stroke: "#2a3746" }} />
          <Area type="monotone" dataKey="requests" name="Requests" stroke={ACCENT} strokeWidth={1.8} fill="url(#fillRequests)" />
          <Area type="monotone" dataKey="errors" name="Errors" stroke={RED} strokeWidth={1.5} fill="url(#fillErrors)" />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

export function LatencyChart({ series }: { series: Point[] }) {
  const data = series.map((point) => ({ ...point, label: fmtTime(point.timestamp) }));
  return (
    <div className="chart-wrap">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data} margin={{ top: 6, right: 4, left: -16, bottom: 0 }}>
          <CartesianGrid stroke={GRID} strokeDasharray="2 4" vertical={false} />
          <XAxis dataKey="label" minTickGap={44} {...axis()} />
          <YAxis width={48} {...axis()} />
          <Tooltip content={<ChartTip />} cursor={{ stroke: "#2a3746" }} />
          <Line type="monotone" dataKey="p95_ms" name="p95" stroke={BLUE} strokeWidth={1.8} dot={false} />
          <Line type="monotone" dataKey="cost_usd" name="Cost (USD)" stroke={AMBER} strokeWidth={1.2} dot={false} hide />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function ProviderBars({ items }: { items: { provider: string; requests: number; cost_usd: number }[] }) {
  if (!items.length) return null;
  const max = Math.max(...items.map((item) => item.requests), 1);
  return (
    <div className="bars">
      {items.map((item) => (
        <div className="bar-row" key={item.provider}>
          <span className="mono truncate" title={item.provider}>{item.provider}</span>
          <div className="bar-track"><div className="bar-fill" style={{ width: `${(item.requests / max) * 100}%` }} /></div>
          <span className="mono" style={{ textAlign: "right" }}>{item.requests.toLocaleString()} · {fmtUsd(item.cost_usd, 3)}</span>
        </div>
      ))}
    </div>
  );
}

export function ErrorBars({ groups }: { groups: { error_class: string; provider: string; count: number }[] }) {
  const totals = new Map<string, number>();
  for (const group of groups) totals.set(group.error_class, (totals.get(group.error_class) ?? 0) + group.count);
  const data = [...totals.entries()].map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count);
  if (!data.length) return null;
  return (
    <div className="chart-wrap" style={{ height: 230 }}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} layout="vertical" margin={{ top: 4, right: 18, left: 8, bottom: 4 }}>
          <CartesianGrid stroke={GRID} horizontal={false} strokeDasharray="2 4" />
          <XAxis type="number" allowDecimals={false} {...axis()} />
          <YAxis type="category" dataKey="name" width={130} {...axis()} />
          <Tooltip content={<ChartTip />} cursor={{ fill: "rgba(255,255,255,0.03)" }} />
          <Bar dataKey="count" name="Errors" fill={RED} radius={[0, 3, 3, 0]} barSize={12} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

export function CostByModelChart({ items }: { items: { model: string; cost_usd: number }[] }) {
  const data = items.slice(0, 8).map((item) => ({ name: item.model, cost: Number(item.cost_usd.toFixed(6)) }));
  if (!data.length) return null;
  return (
    <div className="chart-wrap" style={{ height: 230 }}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 8, right: 6, left: -18, bottom: 0 }}>
          <CartesianGrid stroke={GRID} vertical={false} strokeDasharray="2 4" />
          <XAxis dataKey="name" {...axis()} />
          <YAxis width={56} tickFormatter={(value: number) => fmtUsd(value, 3)} {...axis()} />
          <Tooltip content={<ChartTip />} cursor={{ fill: "rgba(255,255,255,0.03)" }} />
          <Bar dataKey="cost" name="Cost (USD)" fill={ACCENT} radius={[3, 3, 0, 0]} barSize={26} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

export function LatencySummary({ p50, p95, p99 }: { p50: number; p95: number; p99: number }) {
  return (
    <div className="grid grid-3">
      {[["p50", p50], ["p95", p95], ["p99", p99]].map(([label, value]) => (
        <div key={String(label)}>
          <div className="faint small">{label}</div>
          <div className="mono" style={{ fontSize: 17, marginTop: 2 }}>{fmtMs(Number(value))}</div>
        </div>
      ))}
    </div>
  );
}

export function successShare(success: number, total: number): string {
  return total ? pct(success / total) : "—";
}
