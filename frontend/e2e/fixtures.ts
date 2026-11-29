import { expect, type Page } from "@playwright/test";

export const ADMIN_KEY = "e2e-admin";

const STARTED = "2026-01-15T10:00:00.000Z";

export const requests = [
  {
    id: "req_alpha_0001",
    status: "success",
    provider: "mock-primary",
    tenant_id: "tenant-acme",
    feature: "checkout",
    request_class: "interactive",
    routing_reason: "highest priority healthy provider",
    public_model: "smart-chat",
    model: "mock-primary/fast",
    started_at: STARTED,
    latency_ms: 184,
    total_tokens: 240,
    cost_usd: 0.0123,
    cost_source: "gateway_estimate",
    routing_outcome: "success",
    cache_hit: false,
    streamed: false,
    deferred: false,
    failover_count: 0,
    retry_count: 0,
    error_class: null,
    source: "live",
  },
  {
    id: "req_beta_0002",
    status: "error",
    provider: "mock-secondary",
    tenant_id: "tenant-beta",
    feature: "summarize",
    request_class: "batch",
    routing_reason: "failover after timeout",
    public_model: "smart-chat",
    model: "mock-secondary/slow",
    started_at: STARTED,
    latency_ms: 903,
    total_tokens: 88,
    cost_usd: 0.0042,
    cost_source: "gateway_estimate",
    routing_outcome: "error",
    cache_hit: false,
    streamed: false,
    deferred: true,
    failover_count: 1,
    retry_count: 1,
    error_class: "timeout",
    source: "live",
  },
];

export const providers = [
  {
    id: "p1",
    name: "mock-primary",
    kind: "mock",
    public_model: "smart-chat",
    model: "mock-primary/fast",
    priority: 1,
    weight: 1,
    health: { status: "healthy", ewma_latency_ms: 184 },
    breaker: { state: "closed" },
  },
  {
    id: "p2",
    name: "mock-secondary",
    kind: "mock",
    public_model: "smart-chat",
    model: "mock-secondary/slow",
    priority: 2,
    weight: 1,
    health: { status: "degraded", ewma_latency_ms: 903 },
    breaker: { state: "closed" },
  },
];

function overview() {
  return {
    window_minutes: 60,
    data_source: "live",
    totals: {
      requests: 2,
      success: 1,
      errors: 1,
      in_flight_or_other: 0,
      success_rate: 0.5,
      cache_hits: 0,
      cache_hit_rate: 0,
      failovers: 1,
      retries: 1,
      tokens: 328,
      estimated_cost_usd: 0.0165,
      estimated_savings_usd: 0,
    },
    latency: { avg_ms: 543, p50_ms: 184, p95_ms: 903, p99_ms: 903, max_ms: 903 },
    providers: {
      "mock-primary": { requests: 1, errors: 0, cost_usd: 0.0123, tokens: 240 },
      "mock-secondary": { requests: 1, errors: 1, cost_usd: 0.0042, tokens: 88 },
    },
    queue: { pending: 0, running: 0, dead: 0 },
    seed_rows: { requests: 0, note: "none" },
    generated_at: STARTED,
  };
}

function point(timestamp: string) {
  return {
    timestamp,
    requests: 2,
    errors: 1,
    tokens: 328,
    cost_usd: 0.0165,
    p95_ms: 903,
  };
}

function costBucket(cost: number, tokens: number) {
  return {
    requests: 1,
    cost_usd: cost,
    tokens,
    cache_savings_usd: 0,
    errors: 0,
  };
}

function costsFor(url: URL) {
  const tenant = url.searchParams.get("tenant_id");
  const feature = url.searchParams.get("feature");
  const requestClass = url.searchParams.get("request_class");
  const filtered = Boolean(tenant || feature || requestClass);
  const totalCost = tenant === "tenant-beta" ? 0.0042 : 0.0165;
  const totalTokens = tenant === "tenant-beta" ? 88 : 328;
  return {
    window_minutes: Number(url.searchParams.get("window_minutes") ?? "1440"),
    tenants: [
      { id: "tenant-acme", name: "Acme" },
      { id: "tenant-beta", name: "Beta" },
    ],
    filters: {
      tenant_id: tenant,
      feature,
      request_class: requestClass,
      provider: null,
      model: null,
    },
    totals: {
      requests: filtered ? 1 : 2,
      billable_requests: filtered ? 1 : 2,
      estimated_cost_usd: totalCost,
      tokens: totalTokens,
      cache_savings_usd: 0,
      provider_reported_usd: 0,
      gateway_estimated_usd: totalCost,
      unavailable_pricing_usd: 0,
    },
    by_provider: [
      { provider: "mock-primary", ...costBucket(0.0123, 240) },
      { provider: "mock-secondary", ...costBucket(0.0042, 88) },
    ],
    by_model: [
      { model: "mock-primary/fast", ...costBucket(0.0123, 240) },
      { model: "mock-secondary/slow", ...costBucket(0.0042, 88) },
    ],
    by_tenant: tenant === "tenant-beta"
      ? [{ tenant: "Beta", ...costBucket(0.0042, 88) }]
      : tenant === "tenant-acme"
        ? [{ tenant: "Acme", ...costBucket(0.0123, 240) }]
        : [
            { tenant: "Acme", ...costBucket(0.0123, 240) },
            { tenant: "Beta", ...costBucket(0.0042, 88) },
          ],
    by_feature: feature === "summarize"
      ? [{ feature: "summarize", ...costBucket(0.0042, 88) }]
      : feature === "checkout"
        ? [{ feature: "checkout", ...costBucket(0.0123, 240) }]
        : [
            { feature: "checkout", ...costBucket(0.0123, 240) },
            { feature: "summarize", ...costBucket(0.0042, 88) },
          ],
    by_request_class: requestClass === "batch"
      ? [{ request_class: "batch", ...costBucket(0.0042, 88) }]
      : requestClass === "interactive"
        ? [{ request_class: "interactive", ...costBucket(0.0123, 240) }]
        : [
            { request_class: "interactive", ...costBucket(0.0123, 240) },
            { request_class: "batch", ...costBucket(0.0042, 88) },
          ],
    note: "Provider reported and gateway estimated cost stay distinct.",
  };
}

function filterRequests(url: URL) {
  const status = url.searchParams.get("status");
  const provider = url.searchParams.get("provider");
  const source = url.searchParams.get("source");
  const search = url.searchParams.get("search");
  const tenant = url.searchParams.get("tenant_id");
  const feature = url.searchParams.get("feature");
  const requestClass = url.searchParams.get("request_class");
  const items = requests.filter((row) => {
    if (status && row.status !== status) return false;
    if (provider && row.provider !== provider) return false;
    if (source && row.source !== source) return false;
    if (search && !row.id.startsWith(search)) return false;
    if (tenant && row.tenant_id !== tenant) return false;
    if (feature && row.feature !== feature) return false;
    if (requestClass && row.request_class !== requestClass) return false;
    return true;
  });
  const offset = Number(url.searchParams.get("offset") ?? "0");
  const limit = Number(url.searchParams.get("limit") ?? "25");
  return { total: items.length, items: items.slice(offset, offset + limit) };
}

export interface MockState {
  healthStatus: number;
  requestsError: number | null;
  requestsDelayMs: number;
  requestsEmpty: boolean;
  unauthorized: boolean;
  queries: string[];
  costQueries: string[];
}

export async function installMocks(
  page: Page,
  options: { signedIn?: boolean } = {},
): Promise<MockState> {
  const state: MockState = {
    healthStatus: 200,
    requestsError: null,
    requestsDelayMs: 0,
    requestsEmpty: false,
    unauthorized: false,
    queries: [],
    costQueries: [],
  };
  if (options.signedIn !== false) {
    await page.addInitScript(
      ([key, value]) => sessionStorage.setItem(key, value),
      ["shg.admin-key", ADMIN_KEY],
    );
  }
  await page.route("**/api/admin/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const key = request.headers()["x-admin-key"];
    const json = (status: number, body: unknown) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

    if (path === "/api/admin/health") {
      if (key !== ADMIN_KEY || state.healthStatus !== 200) {
        return json(401, { error: { message: "invalid admin key" } });
      }
      return json(200, { status: "ok" });
    }
    if (state.unauthorized || key !== ADMIN_KEY) {
      return json(401, { error: { message: "unauthorized" } });
    }
    if (path === "/api/admin/overview") return json(200, overview());
    if (path === "/api/admin/timeseries") {
      return json(200, { bucket_seconds: 60, series: [point(STARTED)] });
    }
    if (path === "/api/admin/providers") {
      return json(200, { providers, generated_at: STARTED });
    }
    if (path === "/api/admin/costs") {
      state.costQueries.push(url.search);
      return json(200, costsFor(url));
    }
    if (path === "/api/admin/requests") {
      state.queries.push(url.search);
      if (state.requestsDelayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, state.requestsDelayMs));
        state.requestsDelayMs = 0;
      }
      if (state.requestsError !== null) {
        return json(state.requestsError, { error: { message: "ledger unavailable" } });
      }
      if (state.requestsEmpty) return json(200, { total: 0, items: [] });
      return json(200, filterRequests(url));
    }
    const detailMatch = path.match(/^\/api\/admin\/requests\/([^/]+)$/);
    if (detailMatch) {
      const row = requests.find((item) => item.id === detailMatch[1]);
      if (!row) return json(404, { error: { message: "request not found" } });
      return json(200, {
        request: {
          ...row,
          api_key_id: "key-e2e",
          completed_at: STARTED,
          input_tokens: 120,
          output_tokens: 120,
          usage_estimated: false,
          error_message: row.status === "error" ? "upstream timed out" : null,
          request_preview: "Summarize the order status.",
          response_preview: "The order has shipped.",
          request_hash: "hash-e2e",
        },
        events: [
          {
            seq: 1,
            attempt: 1,
            provider: row.provider,
            outcome: row.status,
            error_class: row.error_class,
            latency_ms: row.latency_ms,
            chaos: false,
            detail: { reason: row.routing_reason },
            created_at: STARTED,
          },
        ],
      });
    }
    return json(404, { error: { message: "not mocked: " + path } });
  });
  return state;
}

export async function openRequests(page: Page) {
  await installMocks(page);
  await page.goto("/requests");
  await expect(page.getByRole("heading", { name: "Every attempt, accounted for." })).toBeVisible();
}
