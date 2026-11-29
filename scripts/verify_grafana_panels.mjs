#!/usr/bin/env node
/**
 * Query every provisioned Grafana panel through Grafana's datasource proxy.
 *
 * This verifies the datasource, panel query and returned frames, not just that
 * dashboard JSON exists. It uses the local .env credentials and never prints
 * them. Run against a live Compose stack:
 *
 *   node scripts/verify_grafana_panels.mjs
 */
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const env = {};
try {
  for (const line of readFileSync(resolve(root, ".env"), "utf8").split(/\r?\n/)) {
    const match = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$/);
    if (match) env[match[1]] = match[2].trim().replace(/^"|"$/g, "");
  }
} catch (error) {
  if (error.code !== "ENOENT") throw error;
}
const grafana = process.env.SHG_GRAFANA_URL || "http://127.0.0.1:" + (env.SHG_GRAFANA_PORT || "3001");
const user = process.env.GRAFANA_ADMIN_USER || env.GRAFANA_ADMIN_USER || "admin";
const password = process.env.GRAFANA_ADMIN_PASSWORD || env.GRAFANA_ADMIN_PASSWORD || "admin";
const authorization = "Basic " + Buffer.from(user + ":" + password).toString("base64");
const headers = { Authorization: authorization, "Content-Type": "application/json" };
const dashboardUid = process.env.SHG_GRAFANA_DASHBOARD_UID || "shg-overview";

async function grafanaJson(path, init = {}) {
  const response = await fetch(grafana + path, { headers, ...init });
  if (!response.ok) throw new Error(path + " returned " + response.status + ": " + (await response.text()).slice(0, 300));
  return response.json();
}

function queriesFor(panel) {
  return (panel.targets || []).map((target, index) => {
    const datasource = target.datasource || panel.datasource;
    const query = {
      refId: target.refId || String.fromCharCode(65 + index),
      datasource: { type: datasource.type, uid: datasource.uid },
      intervalMs: 60000,
      maxDataPoints: 500,
    };
    if (datasource.uid === "prometheus") {
      query.expr = target.expr;
      query.instant = false;
      query.range = true;
    } else {
      query.rawSql = target.rawSql;
      query.format = "table";
      query.rawQuery = true;
      query.timezone = "UTC";
    }
    return query;
  });
}

const dashboard = (await grafanaJson("/api/dashboards/uid/" + dashboardUid)).dashboard;
const results = [];
for (const panel of dashboard.panels.slice().sort((left, right) => left.id - right.id)) {
  const body = await grafanaJson("/api/ds/query", {
    method: "POST",
    body: JSON.stringify({
      queries: queriesFor(panel),
      // Match the dashboard's default 1h window so Grafana picks a step that
      // includes the most recent scrape instead of rounding a 24h range to 2m.
      from: process.env.SHG_GRAFANA_FROM || "now-1h",
      to: "now",
      timezone: "UTC",
    }),
  });
  const frames = Object.entries(body.results || {}).map(([ref, result]) => {
    const frame = (result.frames || [])[0];
    const values = frame?.data?.values || [];
    let nonNull = 0;
    for (const column of values.slice(1)) {
      for (const value of column || []) {
        if (value !== null && value !== undefined && Number.isFinite(Number(value))) nonNull += 1;
      }
    }
    return {
      ref,
      error: result.error || null,
      status: result.status || null,
      points: values[0]?.length || 0,
      series: Math.max(0, values.length - 1),
      nonNull,
    };
  });
  results.push({
    id: panel.id,
    title: panel.title,
    type: panel.type,
    datasource: panel.datasource.uid,
    targets: (panel.targets || []).length,
    frames: frames.length ? frames : [{ error: "no result frames" }],
  });
}

const failed = results.filter((panel) => panel.frames.some((frame) => frame.error || !frame.nonNull));
const output = resolve(root, process.env.SHG_GRAFANA_OUTPUT || "docs/grafana-panel-verification.json");
writeFileSync(output, JSON.stringify({ dashboardUid, generatedAt: new Date().toISOString(), panels: results }, null, 2) + "\n");
for (const panel of results) {
  console.log(panel.id + " | " + panel.title + " | " + panel.datasource + " | " + panel.frames.map((frame) => frame.ref + ": " + (frame.error ? "ERROR " + frame.error : frame.nonNull + " non-null values/" + frame.series + " series")).join("; "));
}
console.log(failed.length ? "FAILED: " + failed.length + " panel(s) returned no data" : "OK: all " + results.length + " panels returned data");
process.exit(failed.length ? 1 : 0);
