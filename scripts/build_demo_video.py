"""Build the narrated dashboard walkthrough from the live application.

This is a documentation utility, not part of the gateway runtime. It needs:
  * the compose stack running (backend on 8000, Grafana on 3001),
  * SHG_DEMO_ADMIN_KEY, SHG_DEMO_API_KEY, SHG_DEMO_CHAOS_KEY,
  * Playwright Chromium, ffmpeg, and the optional "edge-tts" package.

Run:  backend/.venv/Scripts/python.exe scripts/build_demo_video.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "docs" / "demo-build"
AUDIO = BUILD / "audio"
RAW = BUILD / "raw"
SCENES_OUT = BUILD / "scenes"
BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000")
GRAFANA = os.environ.get("SHG_GRAFANA_URL", "http://127.0.0.1:3001")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")
GRAFANA_USER = os.environ.get("GRAFANA_ADMIN_USER", "admin")
GRAFANA_PASSWORD = os.environ.get("GRAFANA_ADMIN_PASSWORD", "change-me")
VOICE = "en-US-AndrewNeural"

SCENES = [
    {
        "id": "01-login",
        "path": "/dashboard/",
        "wait": "#admin-key",
        "narration": (
            "Welcome to the Self-Healing LLM Gateway: one OpenAI-compatible endpoint in front of a "
            "ranked fleet of model deployments. Everything you are about to see is the real control "
            "plane. Start by pasting your admin key on the login screen. The key stays in this browser "
            "session, and breaker resets and queue retries are audited. Open the control plane."
        ),
        "action": "login",
    },
    {
        "id": "02-overview",
        "path": "/dashboard/",
        "wait": "text=Routing that recovers itself.",
        "narration": (
            "This is the operations overview. The top cards summarize the last sixty minutes: request "
            "volume, failovers, P ninety-five latency, and estimated spend. Below, request volume and "
            "latency are charted per minute, while the provider fleet shows the live routing order, "
            "health, and observed latency. A degraded provider moves down the routing order automatically. "
            "Use the window and refresh controls to investigate an incident."
        ),
        "action": "overview",
    },
    {
        "id": "03-requests",
        "path": "/dashboard/requests",
        "wait": "text=Every attempt, accounted for.",
        "narration": (
            "The request ledger is the audit trail. Every gateway call has a durable row with status, "
            "chosen provider, routing outcome, latency, tokens, cost, and whether it came from cache or "
            "the live path. Filter by request prefix, status, provider, or source. Click any request to "
            "open its trace: the public and upstream model, attempts, cache decision, usage basis, and "
            "cost provenance, followed by each provider attempt, including injected chaos and failover."
        ),
        "action": "requests",
    },
    {
        "id": "04-providers",
        "path": "/dashboard/providers",
        "wait": "text=Ordered by trust, not luck.",
        "narration": (
            "The provider fleet page explains why traffic went where it did. Each logical deployment "
            "shows its priority and weight, success rate, observed and E W M A latency, context window, "
            "capabilities like streaming and tools, and breaker failures. Routing walks priority bands "
            "first, then weighted random within a band, and advances the candidate list after a retry. "
            "A provider that fails repeatedly is isolated until recovery."
        ),
        "action": "providers",
    },
    {
        "id": "05-breakers",
        "path": "/dashboard/breakers",
        "wait": "text=Fail fast. Probe carefully.",
        "narration": (
            "Circuit breakers are shared through Redis, so every worker sees the same decision. Closed "
            "allows traffic, open fails fast, and half-open admits a limited probe batch. Failures are "
            "counted in a rolling window; repeated opens escalate the cooldown, and the breaker closes "
            "only after the configured number of probe successes. The state-transition log records every "
            "change. From here you can reset a breaker manually, or use the chaos lab to inject a "
            "controlled failure and watch recovery happen."
        ),
        "action": "breakers",
    },
    {
        "id": "06-queue",
        "path": "/dashboard/queue",
        "wait": "text=When capacity is scarce, work waits.",
        "narration": (
            "Deferred work uses a durable Postgres queue. A two-oh-two response gives you a job ID; "
            "workers claim due jobs with skip locked, so multiple replicas can run safely. Redis wake-ups "
            "reduce latency, but polling is the fallback if a signal is lost. Retries use capped "
            "exponential backoff with full jitter, not equal jitter. When the attempt budget is exhausted, "
            "the job is dead-lettered instead of retried forever. Idempotency is scoped per tenant, and "
            "the dashboard exposes pending, running, succeeded, dead, and cancelled jobs."
        ),
        "action": "queue",
    },
    {
        "id": "07-costs",
        "path": "/dashboard/costs",
        "wait": "text=Know what every token costs.",
        "narration": (
            "Cost accounting keeps gateway estimates separate from provider-reported usage. The cards "
            "show billable cost, tokens, cache savings, and provider-reported cost. Cache hits are "
            "excluded from billable spend, and the savings figure is the avoided cost. The breakdowns by "
            "model, provider, and provenance make it clear whether a number is an estimate, "
            "provider-reported, or unavailable because pricing is missing. This is operational "
            "accounting, not an invoice."
        ),
        "action": "costs",
    },
    {
        "id": "08-errors",
        "path": "/dashboard/errors",
        "wait": "text=Failures have a shape.",
        "narration": (
            "Errors are grouped by class and provider. Only terminal failures appear here; retries and "
            "successful failovers stay in the request trace, so the error rate is not inflated by "
            "self-healing. If a class starts clustering, filter the window, identify the provider or "
            "model, and follow the request IDs back to the trace. When the gateway is healthy, this page "
            "is intentionally empty."
        ),
        "action": "errors",
    },
    {
        "id": "09-playground",
        "path": "/dashboard/playground",
        "wait": "text=Exercise the real routing path.",
        "narration": (
            "The playground sends a real OpenAI-compatible request through the same routing path, not a "
            "mock UI. Paste a tenant API key, choose a model, set temperature and max tokens, and write a "
            "prompt. The response shows the provider, attempt count, request ID, latency, and the full "
            "text. The request immediately appears in the ledger, so you can verify routing, cache, token, "
            "and cost behavior end to end."
        ),
        "action": "playground",
    },
    {
        "id": "10-config",
        "path": "/dashboard/config",
        "wait": "text=Policy, made inspectable.",
        "narration": (
            "Configuration shows the policy this process actually resolved: version, environment, retry "
            "envelope, breaker thresholds, cache time-to-live, queue limits, worker concurrency, and "
            "feature flags. Secrets are never returned. The audit page records operator actions such as "
            "breaker resets and queue retries, with actor and timestamp, so changes are attributable."
        ),
        "action": "config",
    },
    {
        "id": "11-audit",
        "path": "/dashboard/audit",
        "wait": "text=Operator actions leave a trail.",
        "narration": (
            "This is the operator audit trail. The breaker reset from the breakers page is recorded "
            "here with its target and timestamp. Use the filter to find an action, target, or actor. "
            "Audit entries survive restarts because they live in Postgres, alongside the request and "
            "routing history."
        ),
        "action": "audit",
    },
    {
        "id": "12-grafana",
        "path": "/login",
        "wait": "text=Requests / minute",
        "narration": (
            "For long-term observability, Prometheus scrapes the gateway and Grafana renders the same "
            "signals: request rate, error ratio, P ninety-five latency, inflight work, failovers and "
            "retries, cache results, queue depth, tokens, and estimated cost. Use the dashboard to spot "
            "trends the console's short window would miss. The README has the full setup, API reference, "
            "architecture notes, and benchmark methodology."
        ),
        "action": "grafana",
    },
]


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True)


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    )
    return float(out.strip())


async def synth_one(scene: dict[str, object], destination: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(
        str(scene["narration"]), VOICE, rate="+2%", pitch="-2Hz"
    )
    await communicate.save(str(destination))


def synthesize() -> dict[str, float]:
    AUDIO.mkdir(parents=True, exist_ok=True)
    durations: dict[str, float] = {}
    for scene in SCENES:
        destination = AUDIO / f"{scene['id']}.mp3"
        if not destination.exists() or destination.stat().st_size == 0:
            asyncio.run(synth_one(scene, destination))
            print("narrated", destination.name)
        durations[str(scene["id"])] = probe_duration(destination)
    return durations


def settle(page, seconds: float) -> None:
    page.wait_for_timeout(int(seconds * 1000))


def capture(durations: dict[str, float], only: set[str] | None = None) -> dict[str, Path]:
    from playwright.sync_api import sync_playwright

    if not ADMIN_KEY or not API_KEY or not CHAOS_KEY:
        raise SystemExit("Set SHG_DEMO_ADMIN_KEY, SHG_DEMO_API_KEY and SHG_DEMO_CHAOS_KEY")

    RAW.mkdir(parents=True, exist_ok=True)
    SCENES_OUT.mkdir(parents=True, exist_ok=True)
    for scene in SCENES:
        scene_id = str(scene["id"])
        if only and scene_id not in only:
            continue
        target = RAW / scene_id
        if target.exists():
            shutil.rmtree(target)

    results: dict[str, Path] = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for scene in SCENES:
            scene_id = str(scene["id"])
            if only and scene_id not in only:
                continue
            audio_seconds = durations[scene_id]
            context = browser.new_context(
                viewport={"width": 1280, "height": 720},
                device_scale_factor=1,
                record_video_dir=str(RAW / scene_id),
                record_video_size={"width": 1280, "height": 720},
            )
            if scene["action"] != "login" and scene["action"] != "grafana":
                context.add_init_script(
                    "(() => {"
                    f"sessionStorage.setItem('shg.admin-key', {json.dumps(ADMIN_KEY)});"
                    f"sessionStorage.setItem('shg.api-key', {json.dumps(API_KEY)});"
                    f"sessionStorage.setItem('shg.chaos-key', {json.dumps(CHAOS_KEY)});"
                    "})()"
                )
            page = context.new_page()
            page.set_default_timeout(20_000)
            action = str(scene["action"])

            if action == "grafana":
                page.goto(GRAFANA + "/login", wait_until="domcontentloaded")
                page.fill('input[name="user"]', GRAFANA_USER)
                page.fill('input[name="password"]', GRAFANA_PASSWORD)
                page.click('button[type="submit"]')
                page.wait_for_timeout(2200)
                page.goto(
                    GRAFANA + "/d/shg-overview?orgId=1&from=now-30m&to=now&refresh=10s",
                    wait_until="domcontentloaded",
                )
                page.wait_for_selector("text=Requests / minute", timeout=30_000)
                settle(page, audio_seconds + 1.5)
            else:
                page.goto(BASE + str(scene["path"]), wait_until="domcontentloaded")
                page.wait_for_selector(str(scene["wait"]))
                if action == "login":
                    settle(page, 3.2)
                    page.fill("#admin-key", ADMIN_KEY)
                    settle(page, audio_seconds * 0.4)
                    page.click('button:has-text("Open control plane")')
                    page.wait_for_selector("text=Routing that recovers itself.")
                    settle(page, audio_seconds * 0.5)
                elif action == "overview":
                    settle(page, audio_seconds * 0.5)
                    page.mouse.wheel(0, 480)
                    settle(page, audio_seconds * 0.25)
                    page.mouse.wheel(0, -480)
                    settle(page, audio_seconds * 0.3)
                elif action == "requests":
                    settle(page, audio_seconds * 0.42)
                    row = page.locator("tbody tr", has_text="failover").first
                    if row.count() == 0:
                        row = page.locator("tbody tr").first
                    row.locator("td a").first.click()
                    page.wait_for_selector("text=Attempt trace")
                    settle(page, audio_seconds * 0.55)
                elif action == "breakers":
                    settle(page, audio_seconds * 0.58)
                    page.locator('button:has-text("Reset breaker")').first.click()
                    page.wait_for_timeout(900)
                    settle(page, audio_seconds * 0.36)
                elif action == "errors":
                    settle(page, audio_seconds * 0.55)
                    page.mouse.wheel(0, 360)
                    settle(page, audio_seconds * 0.4)
                elif action == "playground":
                    settle(page, 1.2)
                    page.fill("#api-key", API_KEY)
                    page.fill(
                        "#prompt",
                        "Explain how ordered failover and a circuit breaker work together.",
                    )
                    page.click('button:has-text("Send request")')
                    page.wait_for_selector("text=200 OK", timeout=30_000)
                    page.evaluate("window.scrollTo({ top: 0, behavior: 'instant' })")
                    settle(page, audio_seconds * 0.75)
                elif action == "config":
                    settle(page, audio_seconds * 0.45)
                    page.mouse.wheel(0, 420)
                    settle(page, audio_seconds * 0.5)
                elif action == "audit":
                    page.wait_for_timeout(1200)
                    settle(page, audio_seconds * 0.7)
                else:
                    settle(page, audio_seconds + 1.5)

            video = page.video
            context.close()
            if video is None:
                raise RuntimeError(f"no recording for {scene_id}")
            source = Path(video.path())
            target = RAW / scene_id / "source.webm"
            shutil.move(str(source), target)
            results[scene_id] = target
            print("recorded", scene_id, f"{audio_seconds:.1f}s audio")
        browser.close()
    return results


def assemble(durations: dict[str, float], recordings: dict[str, Path]) -> None:
    scene_files: list[Path] = []
    for scene in SCENES:
        scene_id = str(scene["id"])
        raw = recordings[scene_id]
        narration = AUDIO / f"{scene_id}.mp3"
        output = SCENES_OUT / f"{scene_id}.mp4"
        video_seconds = probe_duration(raw)
        audio_seconds = durations[scene_id]
        video_filter: list[str] = []
        if video_seconds < audio_seconds + 0.5:
            pad_seconds = audio_seconds + 0.8 - video_seconds
            video_filter = [
                "-vf",
                f"tpad=stop_mode=clone:stop_duration={pad_seconds:.2f}",
            ]
            print(f"padding {scene_id} by {pad_seconds:.1f}s")
        run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw),
                "-i",
                str(narration),
                "-filter_complex",
                "[1:a]aresample=48000,adelay=300|300,apad=pad_dur=2.0[a]",
                *video_filter,
                "-map",
                "0:v",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "25",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "30",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(output),
            ]
        )
        scene_files.append(output)

    concat_file = BUILD / "scenes.txt"
    concat_file.write_text(
        "\n".join(f"file '{path.as_posix()}'" for path in scene_files) + "\n",
        encoding="utf-8",
    )
    final = ROOT / "docs" / "demo-walkthrough.mp4"
    run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(final),
        ]
    )
    poster = ROOT / "docs" / "demo-poster.jpg"
    run(
        [
            "ffmpeg",
            "-y",
            "-ss",
            "4",
            "-i",
            str(scene_files[1]),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(poster),
        ]
    )
    webm = ROOT / "docs" / "demo-walkthrough.webm"
    run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(final),
            "-c:v",
            "libvpx-vp9",
            "-crf",
            "36",
            "-b:v",
            "0",
            "-row-mt",
            "1",
            "-c:a",
            "libopus",
            "-b:a",
            "96k",
            str(webm),
        ]
    )
    print("wrote", final, f"{final.stat().st_size / 1_000_000:.1f} MB")
    print("wrote", poster)
    print("wrote", webm)


def main() -> None:
    durations = synthesize()
    if "--audio-only" in sys.argv:
        for scene_id, seconds in durations.items():
            print(scene_id, f"{seconds:.2f}s")
        return
    if "--assemble-only" in sys.argv:
        recordings = {
            str(scene["id"]): RAW / str(scene["id"]) / "source.webm" for scene in SCENES
        }
        assemble(durations, recordings)
        return
    only = None
    if "--only" in sys.argv:
        only = set(sys.argv[sys.argv.index("--only") + 1].split(","))
    recordings = capture(durations, only=only)
    if "--capture-only" in sys.argv:
        return
    if only:
        recordings = {
            str(scene["id"]): RAW / str(scene["id"]) / "source.webm" for scene in SCENES
        }
    assemble(durations, recordings)


if __name__ == "__main__":
    main()
