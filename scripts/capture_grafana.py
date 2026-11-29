"""Capture the provisioned Grafana dashboard for documentation screenshots."""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def load_local_env() -> None:
    """Load .env without overwriting variables already set by the caller."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> None:
    load_local_env()
    user = os.environ.get("GRAFANA_ADMIN_USER", "admin")
    password = os.environ.get("GRAFANA_ADMIN_PASSWORD", "")
    if not password:
        raise SystemExit("Set GRAFANA_ADMIN_PASSWORD or add it to .env")
    url = os.environ.get("SHG_GRAFANA_URL", "http://127.0.0.1:3001")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page.goto(url + "/login", wait_until="domcontentloaded")
        page.fill('input[name="user"]', user)
        page.fill('input[name="password"]', password)
        page.click('button[type="submit"]')
        page.wait_for_timeout(2500)
        page.goto(
            url + "/d/shg-overview?orgId=1&from=now-30m&to=now&refresh=10s",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("text=Requests / minute", timeout=30_000)
        page.wait_for_timeout(3500)
        target = ROOT / "docs" / "screenshots" / "13-grafana.png"
        page.screenshot(path=str(target))
        browser.close()
    print("captured", target)


if __name__ == "__main__":
    main()
