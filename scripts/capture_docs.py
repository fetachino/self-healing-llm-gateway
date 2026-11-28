"""Capture real dashboard screenshots and a short walkthrough video."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "docs" / "screenshots"
RAW_VIDEO = ROOT / "docs" / "video-raw"
BASE = os.environ.get("SHG_BASE_URL", "http://127.0.0.1:8000")
ADMIN_KEY = os.environ.get("SHG_DEMO_ADMIN_KEY", "")
API_KEY = os.environ.get("SHG_DEMO_API_KEY", "")
CHAOS_KEY = os.environ.get("SHG_DEMO_CHAOS_KEY", "")

if not ADMIN_KEY or not API_KEY or not CHAOS_KEY:
    raise SystemExit(
        "Set SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY, and SHG_DEMO_CHAOS_KEY; "
        "the capture script does not ship credentials."
    )


def settle(page, ms: int = 1600) -> None:
    page.wait_for_timeout(ms)


def main() -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    RAW_VIDEO.mkdir(parents=True, exist_ok=True)
    console_errors: list[str] = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        page.on("pageerror", lambda error: console_errors.append(str(error)))
        page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)

        page.goto(BASE + "/dashboard", wait_until="domcontentloaded")
        page.wait_for_selector("#admin-key")
        settle(page, 800)
        page.screenshot(path=str(SHOTS / "01-login.png"))

        page.fill("#admin-key", ADMIN_KEY)
        page.click("button:has-text(\"Open control plane\")")
        page.wait_for_selector("text=Routing that recovers itself.")
        settle(page, 2200)
        page.screenshot(path=str(SHOTS / "02-overview.png"))

        page.goto(BASE + "/dashboard/requests", wait_until="domcontentloaded")
        page.wait_for_selector("text=Every attempt, accounted for.")
        settle(page, 1600)
        page.screenshot(path=str(SHOTS / "03-requests.png"))

        page.click("tbody tr:first-child td a")
        page.wait_for_selector("text=Attempt trace")
        settle(page, 1200)
        page.screenshot(path=str(SHOTS / "04-request-detail.png"))

        page.goto(BASE + "/dashboard/providers", wait_until="domcontentloaded")
        page.wait_for_selector("text=Ordered by trust, not luck.")
        settle(page, 1400)
        page.screenshot(path=str(SHOTS / "05-providers.png"))

        page.goto(BASE + "/dashboard/costs", wait_until="domcontentloaded")
        page.wait_for_selector("text=Know what every token costs.")
        settle(page, 1600)
        page.screenshot(path=str(SHOTS / "06-costs.png"))

        page.goto(BASE + "/dashboard/errors", wait_until="domcontentloaded")
        page.wait_for_selector("text=Failures have a shape.")
        settle(page, 1400)
        page.screenshot(path=str(SHOTS / "07-errors.png"))

        page.goto(BASE + "/dashboard/queue", wait_until="domcontentloaded")
        page.wait_for_selector("text=When capacity is scarce, work waits.")
        settle(page, 1200)
        page.screenshot(path=str(SHOTS / "08-queue.png"))

        page.goto(BASE + "/dashboard/playground", wait_until="domcontentloaded")
        page.wait_for_selector("text=Exercise the real routing path.")
        settle(page, 800)
        page.fill("#api-key", API_KEY)
        page.fill("#prompt", "In two sentences, explain why ordered failover beats a single retry loop.")
        page.click("button:has-text(\"Send request\")")
        page.wait_for_selector("text=200 OK", timeout=30000)
        settle(page, 1200)
        page.screenshot(path=str(SHOTS / "09-playground.png"))

        page.goto(BASE + "/dashboard/config", wait_until="domcontentloaded")
        page.wait_for_selector("text=Policy, made inspectable.")
        settle(page, 1200)
        page.screenshot(path=str(SHOTS / "10-config.png"))

        page.goto(BASE + "/dashboard/audit", wait_until="domcontentloaded")
        page.wait_for_selector("text=Operator actions leave a trail.")
        settle(page, 1000)
        page.screenshot(path=str(SHOTS / "11-audit.png"))

        # Cause a real breaker opening, then capture the resilience view while faults are armed.
        with httpx.Client(base_url=BASE, timeout=30.0) as client:
            client.post(
                "/internal/chaos",
                json={"provider": "mock-primary", "mode": "server_error", "rate": 1.0, "duration_seconds": 60},
                headers={"X-Chaos-Key": CHAOS_KEY},
            ).raise_for_status()
            for index in range(3):
                client.post(
                    "/v1/chat/completions",
                    json={"model": "smart-chat", "messages": [{"role": "user", "content": f"breaker evidence {index}"}], "temperature": 0.4},
                    headers={"Authorization": f"Bearer {API_KEY}"},
                )
        page.goto(BASE + "/dashboard/breakers", wait_until="domcontentloaded")
        page.wait_for_selector("text=Fail fast. Probe carefully.")
        settle(page, 1600)
        page.screenshot(path=str(SHOTS / "12-breakers.png"))

        context.close()

        # Walkthrough video, same real application.
        video_context = browser.new_context(
            viewport={"width": 1280, "height": 720},
            record_video_dir=str(RAW_VIDEO),
            record_video_size={"width": 1280, "height": 720},
        )
        video_page = video_context.new_page()
        video_page.goto(BASE + "/dashboard", wait_until="domcontentloaded")
        video_page.wait_for_selector("#admin-key")
        video_page.fill("#admin-key", ADMIN_KEY)
        video_page.click("button:has-text(\"Open control plane\")")
        video_page.wait_for_selector("text=Routing that recovers itself.")
        video_page.wait_for_timeout(3000)
        for path, text in [
            ("/dashboard/requests", "Every attempt, accounted for."),
            ("/dashboard/providers", "Ordered by trust, not luck."),
            ("/dashboard/costs", "Know what every token costs."),
            ("/dashboard/queue", "When capacity is scarce, work waits."),
            ("/dashboard/config", "Policy, made inspectable."),
        ]:
            video_page.goto(BASE + path, wait_until="domcontentloaded")
            video_page.wait_for_selector(f"text={text}")
            video_page.wait_for_timeout(2600)
            video_page.mouse.wheel(0, 320)
            video_page.wait_for_timeout(900)
            video_page.mouse.wheel(0, -320)
            video_page.wait_for_timeout(500)
        video_page.goto(BASE + "/dashboard", wait_until="domcontentloaded")
        video_page.wait_for_selector("text=Routing that recovers itself.")
        video_page.wait_for_timeout(3200)
        video_path = video_page.video.path() if video_page.video else None
        video_context.close()
        browser.close()

    with httpx.Client(base_url=BASE, timeout=30.0) as client:
        client.delete("/internal/chaos/mock-primary", headers={"X-Chaos-Key": CHAOS_KEY})
        client.post("/api/admin/breakers/mock-primary/reset", headers={"X-Admin-Key": ADMIN_KEY})

    if video_path:
        destination = ROOT / "docs" / "demo-walkthrough.webm"
        shutil.copy2(video_path, destination)
        print("video:", destination)
    print("console errors:", console_errors[:10])
    print("screenshots:", sorted(path.name for path in SHOTS.glob("*.png")))


if __name__ == "__main__":
    main()
