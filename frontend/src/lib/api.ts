export class ApiError extends Error {
  status: number;
  code: string | undefined;
  constructor(status: number, message: string, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

const ADMIN_STORAGE = "shg.admin-key";
const CHAOS_STORAGE = "shg.chaos-key";
const APIKEY_STORAGE = "shg.api-key";

export function getAdminKey(): string {
  return sessionStorage.getItem(ADMIN_STORAGE) ?? "";
}
export function setAdminKey(value: string): void {
  if (value) sessionStorage.setItem(ADMIN_STORAGE, value);
  else sessionStorage.removeItem(ADMIN_STORAGE);
}
export function getChaosKey(): string {
  return sessionStorage.getItem(CHAOS_STORAGE) ?? "";
}
export function setChaosKey(value: string): void {
  if (value) sessionStorage.setItem(CHAOS_STORAGE, value);
  else sessionStorage.removeItem(CHAOS_STORAGE);
}
export function getApiKey(): string {
  return sessionStorage.getItem(APIKEY_STORAGE) ?? "";
}
export function setApiKey(value: string): void {
  if (value) sessionStorage.setItem(APIKEY_STORAGE, value);
  else sessionStorage.removeItem(APIKEY_STORAGE);
}

async function request<T>(path: string, init: RequestInit = {}, extraHeaders: Record<string, string> = {}): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init.body ? { "Content-Type": "application/json" } : {}),
    ...extraHeaders,
  };
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    let code: string | undefined;
    try {
      const body = (await response.json()) as { detail?: unknown; error?: { message?: string; code?: string } };
      if (body?.error?.message) message = body.error.message;
      else if (typeof body?.detail === "string") message = body.detail;
      code = body?.error?.code;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(response.status, message, code);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export function apiGet<T>(path: string): Promise<T> {
  return request<T>(path, {}, { "X-Admin-Key": getAdminKey() });
}
export function apiPost<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) }, { "X-Admin-Key": getAdminKey() });
}

export function chaosGet<T>(): Promise<T> {
  return request<T>("/internal/chaos", {}, { "X-Chaos-Key": getChaosKey() });
}
export function chaosPost<T>(body: unknown): Promise<T> {
  return request<T>("/internal/chaos", { method: "POST", body: JSON.stringify(body) }, { "X-Chaos-Key": getChaosKey() });
}
export function chaosDelete<T>(provider: string): Promise<T> {
  return request<T>(`/internal/chaos/${encodeURIComponent(provider)}`, { method: "DELETE" }, { "X-Chaos-Key": getChaosKey() });
}

export interface ChatMessage {
  role: "system" | "user" | "assistant";
  content: string;
}

export async function chatCompletion(body: {
  model: string;
  messages: ChatMessage[];
  temperature?: number;
  max_tokens?: number;
  stream?: boolean;
}): Promise<{ data: unknown; latencyMs: number; requestId: string | null; provider: string | null; attempts: string | null }> {
  const started = performance.now();
  const response = await fetch("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${getApiKey()}`,
    },
    body: JSON.stringify(body),
  });
  const latencyMs = performance.now() - started;
  const payload = (await response.json()) as unknown;
  if (!response.ok) {
    const err = payload as { error?: { message?: string; code?: string } };
    throw new ApiError(response.status, err?.error?.message ?? "Request failed", err?.error?.code);
  }
  return {
    data: payload,
    latencyMs,
    requestId: response.headers.get("X-Request-Id"),
    provider: response.headers.get("X-Gateway-Provider"),
    attempts: response.headers.get("X-Gateway-Attempts"),
  };
}
