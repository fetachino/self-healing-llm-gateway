import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet } from "./api";

interface ResourceState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  updatedAt: number | null;
}

export function useResource<T>(path: string, intervalMs = 5000) {
  const [state, setState] = useState<ResourceState<T>>({ data: null, error: null, loading: true, updatedAt: null });
  const [nonce, setNonce] = useState(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const load = async () => {
      try {
        const data = await apiGet<T>(path);
        if (!alive) return;
        setState({ data, error: null, loading: false, updatedAt: Date.now() });
      } catch (error) {
        if (!alive || controller.signal.aborted) return;
        setState((prev) => ({
          data: prev.data,
          error: error instanceof Error ? error.message : "Request failed",
          loading: false,
          updatedAt: prev.updatedAt,
        }));
      }
      if (alive && intervalMs > 0) timer = setTimeout(load, intervalMs);
    };
    void load();

    const onVisible = () => {
      if (document.visibilityState === "visible" && !timer) void load();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      alive = false;
      controller.abort();
      document.removeEventListener("visibilitychange", onVisible);
      if (timer) clearTimeout(timer);
    };
  }, [path, intervalMs, nonce]);

  const refresh = useCallback(() => setNonce((value) => value + 1), []);
  return { ...state, refresh };
}

export function useNow(intervalMs = 1000): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}

export function usePageTitle(title: string): void {
  useEffect(() => {
    document.title = `${title} · Gateway Control`;
  }, [title]);
}
