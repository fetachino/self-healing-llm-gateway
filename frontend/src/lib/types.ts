export interface LatencyStats {
  avg_ms: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  max_ms: number;
}

export interface Totals {
  requests: number;
  success: number;
  errors: number;
  in_flight_or_other: number;
  success_rate: number;
  cache_hits: number;
  cache_hit_rate: number;
  failovers: number;
  retries: number;
  tokens: number;
  estimated_cost_usd: number;
  estimated_savings_usd: number;
}

export interface Overview {
  window_minutes: number;
  data_source: string;
  totals: Totals;
  latency: LatencyStats;
  providers: Record<string, { requests: number; errors: number; cost_usd: number; tokens: number }>;
  queue: Record<string, number>;
  seed_rows: { requests: number; note: string };
  generated_at: string;
}

export interface Point {
  timestamp: string;
  requests: number;
  errors: number;
  tokens: number;
  cost_usd: number;
  p95_ms: number;
}
export interface Timeseries { bucket_seconds: number; series: Point[] }

export interface Breaker {
  state: string;
  failures_in_window?: number;
  opened_at?: number;
  cooldown_ms?: number;
  cooldown_remaining_ms?: number;
  probes?: number;
  escalations?: number;
  healthy?: boolean;
  open_reason?: string | null;
  probe_successes?: number;
  required_probes?: number;
  last_probe_result?: string | null;
  error_rate_threshold?: number;
  latency_p95_threshold_ms?: number;
  min_observations?: number;
  opened_error_rate?: number | null;
  opened_p95_ms?: number | null;
  opened_samples?: number | null;
  health?: ProviderHealth;
}

export interface ProviderHealth {
  status: string;
  successes?: number;
  failures?: number;
  consecutive_failures?: number;
  success_rate?: number;
  error_rate?: number;
  ewma_latency_ms?: number;
  p50_ms?: number;
  p95_ms?: number;
  p99_ms?: number;
  sample_count?: number;
  sufficient_samples?: boolean;
  error_classes?: Record<string, number>;
  last_failure_at?: string | number | null;
  last_success_at?: string | number | null;
}

export interface Provider {
  id: string;
  name: string;
  kind: string;
  public_model: string;
  model: string;
  litellm_model?: string | null;
  api_base?: string | null;
  api_key_env?: string | null;
  priority: number;
  weight: number;
  enabled?: boolean;
  timeout_seconds?: number | null;
  input_price_per_mtok: number;
  output_price_per_mtok: number;
  context_window: number;
  supports_streaming: boolean;
  supports_tools: boolean;
  base_latency_ms?: number;
  health: ProviderHealth;
  breaker: Breaker;
  recent: { attempts: number; successes: number; failures: number; avg_latency_ms: number };
  adapter_ready: boolean;
}

export interface RequestItem {
  id: string;
  status: string;
  provider: string | null;
  tenant_id?: string;
  feature?: string;
  request_class?: string;
  routing_reason?: string | null;
  public_model: string;
  model: string;
  started_at: string;
  latency_ms: number | null;
  total_tokens: number | null;
  cost_usd: number;
  cost_source: string;
  pricing_version?: string | null;
  retry_cost_usd?: number;
  retry_provider?: string | null;
  retry_total_tokens?: number;
  cached_input_tokens?: number;
  billable_cost_usd?: number;
  billable_tokens?: number;
  hedge_provider?: string | null;
  hedge_outcome?: string | null;
  hedge_latency_ms?: number | null;
  hedge_cost_usd?: number;
  hedge_total_tokens?: number;
  hedge_cost_source?: string | null;
  routing_outcome: string;
  cache_hit: boolean;
  streamed: boolean;
  deferred: boolean;
  failover_count: number;
  retry_count: number;
  error_class: string | null;
  source: string;
}
export interface RequestDetail {
  request: RequestItem & {
    tenant_id: string;
    api_key_id: string;
    completed_at: string | null;
    input_tokens: number | null;
    output_tokens: number | null;
    usage_estimated: boolean;
    error_message: string | null;
    request_preview: string;
    response_preview: string;
    request_hash: string | null;
    attempt_ledger: {
      id: number;
      attempt: number;
      provider: string;
      model: string | null;
      outcome: string;
      is_hedge: boolean;
      error_class: string | null;
      latency_ms: number | null;
      tokens: {
        input: number;
        output: number;
        cached_input: number;
        total: number;
        estimated: boolean;
      };
      cost: {
        usd: number;
        source: string;
        pricing_version: string | null;
        provider_reported_usd: number | null;
        gateway_estimated_usd: number;
      };
    }[];
    retry: { provider: string | null; providers?: string[]; cost_usd: number; tokens: number } | null;
  };
  events: {
    seq: number;
    attempt: number;
    provider: string | null;
    outcome: string;
    error_class: string | null;
    latency_ms: number | null;
    chaos: boolean;
    is_hedge?: boolean;
    detail: Record<string, unknown> | null;
    created_at: string;
  }[];
}

export interface QueueJob {
  id: string;
  state: string;
  attempts: number;
  max_attempts: number;
  created_at: string;
  next_attempt_at: string;
  completed_at: string | null;
  last_error: string | null;
  request_id: string | null;
  idempotency_key: string | null;
}
export interface QueueView { depth: Record<string, number>; worker_running: boolean; items: QueueJob[] }

export interface CostBucket {
  requests: number;
  cost_usd: number;
  tokens: number;
  cache_savings_usd: number;
  errors: number;
}

export interface Costs {
  window_minutes: number;
  tenants: { id: string; name: string }[];
  filters: { tenant_id: string | null; feature: string | null; request_class: string | null; provider: string | null; model: string | null };
  totals: {
    requests: number;
    billable_requests: number;
    estimated_cost_usd: number;
    tokens: number;
    cache_savings_usd: number;
    provider_reported_usd: number;
    gateway_estimated_usd: number;
    unavailable_pricing_usd: number;
  };
  by_provider: ({ provider: string } & CostBucket)[];
  by_model: ({ model: string } & CostBucket)[];
  by_tenant: ({ tenant: string } & CostBucket)[];
  by_feature: ({ feature: string } & CostBucket)[];
  by_request_class: ({ request_class: string } & CostBucket)[];
  note: string;
}

export interface ErrorsView {
  groups: { error_class: string; provider: string; count: number }[];
  recent: {
    id: string;
    provider: string | null;
    public_model: string;
    error_class: string | null;
    error_message: string;
    started_at: string;
    latency_ms: number | null;
    retry_count: number;
    failover_count: number;
  }[];
}

export interface BreakersView {
  breakers: Record<string, Breaker>;
  transitions: {
    provider: string;
    from: string;
    to: string;
    reason: string;
    request_id: string | null;
    created_at: string;
  }[];
}

export interface ChaosSpec {
  provider: string;
  mode: string;
  rate: number;
  latency_ms?: number;
  remaining?: number;
  expires_at?: number;
  note?: string;
}
export interface ChaosView { enabled: boolean; active: Record<string, ChaosSpec>; note: string }

export interface ConfigView {
  app: Record<string, string | number | boolean>;
  routing: Record<string, number>;
  breaker: Record<string, number>;
  cache: Record<string, number | boolean>;
  queue: Record<string, number | boolean>;
  features: Record<string, boolean>;
  models: string[];
  providers: Provider[];
}

export interface AuditView {
  items: { id: string; actor: string; action: string; target: string; detail: Record<string, unknown>; created_at: string }[];
}

export interface HealthView {
  status: string;
  checks: { name: string; ok: boolean; detail: string }[];
  tenants: number;
  providers: number;
  version: string;
  generated_at: string;
}

export interface ChatResult {
  id: string;
  model: string;
  choices: { message: { role: string; content: string }; finish_reason: string }[];
  usage?: { prompt_tokens: number; completion_tokens: number; total_tokens: number };
}

