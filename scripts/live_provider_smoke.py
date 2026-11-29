"""Optional live smoke test for the three LiteLLM provider families.

This script is never part of CI. It performs real, billable provider calls and
therefore requires an explicit opt-in:

    SHG_LIVE_PROVIDER_SMOKE=1 SHG_LIVE_PROVIDER_MAX_TOKENS=8 \
      python scripts/live_provider_smoke.py

Provider keys are read from OPENAI_API_KEY, ANTHROPIC_API_KEY and
GEMINI_API_KEY. Missing keys are reported as skipped, never as a pass.
"""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.providers.base import Deployment, ProviderRequest  # noqa: E402


@dataclass(frozen=True)
class LiveCase:
    name: str
    model: str
    key_env: str


CASES = (
    LiveCase("openai", "openai/gpt-4o-mini", "OPENAI_API_KEY"),
    LiveCase("anthropic", "anthropic/claude-3-5-haiku-latest", "ANTHROPIC_API_KEY"),
    LiveCase("gemini", "gemini/gemini-2.0-flash", "GEMINI_API_KEY"),
)


def deployment(case: LiveCase) -> Deployment:
    return Deployment(
        id=case.name,
        name=f"litellm-{case.name}",
        kind="litellm",
        public_model="smart-chat",
        model=case.model,
        litellm_model=case.model,
        api_base=None,
        api_key_env=case.key_env,
        priority=1,
        weight=1.0,
        timeout_seconds=30.0,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        context_window=128000,
        supports_streaming=True,
        supports_tools=False,
    )


async def main() -> int:
    if os.environ.get("SHG_LIVE_PROVIDER_SMOKE") != "1":
        print("skipped: set SHG_LIVE_PROVIDER_SMOKE=1 to allow real provider calls")
        return 0
    from app.providers.litellm_provider import LiteLLMProvider  # noqa: PLC0415

    max_tokens = int(os.environ.get("SHG_LIVE_PROVIDER_MAX_TOKENS", "8"))
    adapter = LiteLLMProvider()
    failures = 0
    for case in CASES:
        if not os.environ.get(case.key_env):
            print(f"{case.name}: skipped ({case.key_env} is not set)")
            continue
        request = ProviderRequest(
            messages=[{"role": "user", "content": "Reply with the single word OK."}],
            model=case.model,
            max_tokens=max_tokens,
            temperature=0.0,
            timeout_seconds=30.0,
        )
        try:
            result = await adapter.complete(deployment(case), request)
            if not result.content.strip():
                raise RuntimeError("empty completion")
            print(
                f"{case.name}: ok model={case.model} "
                f"tokens={result.usage.total_tokens} estimated={result.usage.estimated}"
            )
        except Exception as exc:  # pragma: no cover - live network path
            failures += 1
            print(f"{case.name}: FAILED {type(exc).__name__}: {exc}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
