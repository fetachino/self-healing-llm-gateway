"""Generate genuine demo traffic against a running gateway.

Every number shown in the dashboard screenshots produced from this run comes from
these real HTTP requests; nothing is inserted directly into the database.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from collections import Counter

import httpx

BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")

if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
    raise SystemExit(
        "Set SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY, and SHG_DEMO_CHAOS_KEY; "
        "the demo scripts do not ship credentials."
    )

AUTH = {"Authorization": f"Bearer {API_KEY}"}
ADMIN = {"X-Admin-Key": ADMIN_KEY}
CHAOS = {"X-Chaos-Key": CHAOS_KEY}

PROMPTS = [
    "Summarize the role of a circuit breaker in provider routing.",
    "List three signals that indicate a degraded upstream.",
    "Explain idempotency keys for deferred completions.",
    "Draft a one-line status update for a failover event.",
    "What does a p95 latency budget protect?",
    "Describe how a half-open probe should behave.",
]


async def completion(client: httpx.AsyncClient, prompt: str, **overrides: object) -> httpx.Response:
    body = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": 120,
        **overrides,
    }
    return await client.post("/v1/chat/completions", json=body, headers=AUTH)


async def wait_for_gateway(client: httpx.AsyncClient) -> None:
    for _ in range(90):
        try:
            response = await client.get("/healthz")
            if response.status_code == 200:
                print("gateway ready")
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1)
    raise SystemExit("gateway did not become ready")


async def chaos(client: httpx.AsyncClient, provider: str, mode: str, rate: float, seconds: int) -> None:
    response = await client.post(
        "/internal/chaos",
        json={"provider": provider, "mode": mode, "rate": rate, "duration_seconds": seconds, "latency_ms": 400},
        headers=CHAOS,
    )
    response.raise_for_status()
    print(f"armed {mode} on {provider} at rate {rate}")


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=90.0) as client:
        await wait_for_gateway(client)
        statuses: Counter[int] = Counter()
        cache_hits = 0
        failovers = 0

        # 1. Baseline traffic across both public models.
        for index in range(36):
            prompt = PROMPTS[index % len(PROMPTS)]
            model = "fast-chat" if index % 6 == 0 else "smart-chat"
            response = await completion(client, f"{prompt} (run {index})", model=model)
            statuses[response.status_code] += 1
            cache_hits += response.headers.get("X-Gateway-Cache") == "hit"
            failovers += int(response.headers.get("X-Gateway-Failovers", "0") or 0)

        # 2. Exact-match cache: temperature zero, identical bodies.
        cache_prompt = "Return the single word READY. This exact prompt is cached."
        for _ in range(6):
            response = await completion(client, cache_prompt, temperature=0)
            statuses[response.status_code] += 1
            cache_hits += response.headers.get("X-Gateway-Cache") == "hit"

        # 3. Real failover: 60% of primary calls fail, retries advance to the secondary.
        await chaos(client, "mock-primary", "server_error", 0.6, 18)
        for index in range(14):
            response = await completion(client, f"Failover exercise {index}: {PROMPTS[index % len(PROMPTS)]}")
            statuses[response.status_code] += 1
            failovers += int(response.headers.get("X-Gateway-Failovers", "0") or 0)
            cache_hits += response.headers.get("X-Gateway-Cache") == "hit"
        print("chaos cleared; waiting for cooldown and half-open recovery")
        await client.delete("/internal/chaos/mock-primary", headers=CHAOS)
        await asyncio.sleep(11)
        for index in range(8):
            response = await completion(client, f"Recovery probe {index}: {PROMPTS[index % len(PROMPTS)]}")
            statuses[response.status_code] += 1
            failovers += int(response.headers.get("X-Gateway-Failovers", "0") or 0)

        # 4. Streaming request, consumed as SSE.
        chunks = 0
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "Stream a short operational checklist."}],
                "temperature": 0.5,
                "stream": True,
            },
            headers=AUTH,
        ) as response:
            statuses[response.status_code] += 1
            async for line in response.aiter_lines():
                if line.startswith("data:") and "[DONE]" not in line:
                    chunks += 1

        # 5. Deferred queue with unique idempotency keys, then poll to completion.
        jobs: list[str] = []
        for index in range(3):
            response = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "smart-chat",
                    "messages": [{"role": "user", "content": f"Deferred workload {index}: classify a support ticket."}],
                    "deferred": True,
                    "idempotency_key": f"demo-deferred-{uuid.uuid4().hex[:10]}",
                },
                headers=AUTH,
            )
            statuses[response.status_code] += 1
            if response.status_code == 202:
                jobs.append(response.json()["id"])

        deferred_states: dict[str, str] = {}
        for _ in range(30):
            for job_id in jobs:
                response = await client.get(f"/v1/deferred/{job_id}", headers=AUTH)
                state = response.headers.get("X-Deferred-Status") or response.json().get("status", "unknown")
                deferred_states[job_id] = state
            if jobs and all(state == "succeeded" for state in deferred_states.values()):
                break
            await asyncio.sleep(1)

        # 6. A real terminal error for the diagnostics view.
        response = await completion(client, "This model does not exist.", model="missing-model")
        statuses[response.status_code] += 1

        overview = (await client.get("/api/admin/overview?window_minutes=60", headers=ADMIN)).json()
        print("status codes:", dict(sorted(statuses.items())))
        print("cache hits:", cache_hits, "failover attempts:", failovers, "stream chunks:", chunks)
        print("deferred states:", Counter(deferred_states.values()))
        print("gateway totals:", overview["totals"])


if __name__ == "__main__":
    asyncio.run(main())
