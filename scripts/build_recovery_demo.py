"""Build the short, evidence-first recovery drill video from the live gateway.

This utility is intentionally separate from the full dashboard walkthrough. It:
  * clears the demo breaker and rolling-health keys,
  * records the real dashboard while the mock primary is failed and recovered,
  * captures the actual API and breaker snapshots into a JSON evidence file,
  * synthesizes narration and muxes the recording to MP4, WebM and a poster.

It never calls a paid provider. The mock fleet is the only traffic source.

Run from the repository root with the Compose stack up:
  backend/.venv/Scripts/python.exe scripts/build_recovery_demo.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'docs' / 'recovery-demo-build'
AUDIO = BUILD / 'audio'
OUT = ROOT / 'docs'
BASE = os.environ.get('SHG_BASE_URL', 'http://127.0.0.1:8000')
GRAFANA = os.environ.get('SHG_GRAFANA_URL', 'http://127.0.0.1:3001')
API_KEY = os.environ.get('SHG_DEMO_API_KEY', '')
ADMIN_KEY = os.environ.get('SHG_DEMO_ADMIN_KEY', '')
CHAOS_KEY = os.environ.get('SHG_DEMO_CHAOS_KEY', '')
GRAFANA_USER = os.environ.get('GRAFANA_ADMIN_USER', 'admin')
GRAFANA_PASSWORD = os.environ.get('GRAFANA_ADMIN_PASSWORD', 'change-me')
VOICE = 'en-US-AndrewNeural'
PRE_ROLL = 1.0

POINTER_SCRIPT = """
(() => {
  const install = () => {
    if (!document.body || document.getElementById('shg-pointer')) return;
    const style = document.createElement('style');
    style.textContent = `
      #shg-pointer { position: fixed; left: 640px; top: 360px; width: 26px; height: 34px;
        pointer-events: none; z-index: 2147483647; filter: drop-shadow(0 2px 4px rgba(0,0,0,.55)); }
      .shg-ripple { position: fixed; width: 42px; height: 42px; margin: 0; border: 3px solid #38bdf8;
        border-radius: 50%; pointer-events: none; z-index: 2147483646; transform: translate(-50%,-50%);
        animation: shg-ripple .55s ease-out forwards; }
      @keyframes shg-ripple { from { opacity: 1; scale: .35; } to { opacity: 0; scale: 1.5; } }
    `;
    document.head.appendChild(style);
    const pointer = document.createElement('div');
    pointer.id = 'shg-pointer';
    pointer.innerHTML = '<svg viewBox="0 0 26 34" width="26" height="34"><path d="M3 2 L3 27 L9 21 L14 32 L19 30 L14 19 L23 19 Z" fill="#f8fafc" stroke="#0f172a" stroke-width="2" stroke-linejoin="round"/></svg>';
    document.body.appendChild(pointer);
    const place = (event) => {
      pointer.style.left = event.clientX + 'px';
      pointer.style.top = event.clientY + 'px';
    };
    window.addEventListener('mousemove', place, true);
    window.addEventListener('mousedown', (event) => {
      place(event);
      const ripple = document.createElement('div');
      ripple.className = 'shg-ripple';
      ripple.style.left = event.clientX + 'px';
      ripple.style.top = event.clientY + 'px';
      document.body.appendChild(ripple);
      ripple.addEventListener('animationend', () => ripple.remove());
    }, true);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
  else install();
})();
"""

if not API_KEY or not ADMIN_KEY or not CHAOS_KEY:
    raise SystemExit('Set SHG_DEMO_API_KEY, SHG_DEMO_ADMIN_KEY and SHG_DEMO_CHAOS_KEY')

AUTH = {'Authorization': f'Bearer {API_KEY}'}
ADMIN = {'X-Admin-Key': ADMIN_KEY}
CHAOS = {'X-Chaos-Key': CHAOS_KEY}

SEGMENTS = [
    {
        'id': '01-home',
        'title': 'Healthy gateway at the operations overview',
        'text': (
            'This is the gateway operations overview. Requests are flowing across a ranked provider fleet, every breaker is closed, and all providers are healthy. It shows fleet health, routing order, request volume and recent traffic in one place.'
        ),
    },
    {
        'id': '02-threshold',
        'title': 'Controlled failure crosses the threshold',
        'text': (
            'I inject a hundred percent server errors on the primary. Every request fails over to the secondary while the health window records the failures. The error rate crosses the threshold, and the breaker opens automatically. The primary is removed only after enough evidence accumulates.'
        ),
    },
    {
        'id': '03-failover',
        'title': 'Failover keeps requests available',
        'text': (
            'The open breaker removes the primary from the candidate list. Traffic continues on the secondary, and the ledger attributes each successful failover. The client still receives one normal completion.'
        ),
    },
    {
        'id': '04-half-open',
        'title': 'Cooldown, then a single probe',
        'text': (
            'I clear the fault and wait out the cooldown. The breaker admits one probe. The probe succeeds, but the breaker stays half open because two successful probes are required. This is the recovery gate, not a blind close.'
        ),
    },
    {
        'id': '05-closed',
        'title': 'Successful probe closes the breaker',
        'text': (
            'The second probe succeeds, so the breaker closes. Traffic returns to the primary, which is preferred again.'
        ),
    },
    {
        'id': '06-attribution',
        'title': 'The ledger preserves attribution',
        'text': (
            'The request trace preserves request class, serving provider, routing reason, and the failed primary attempt before the secondary success. Attribution survives retries and failover.'
        ),
    },
    {
        'id': '07-metrics',
        'title': 'Metrics and Grafana evidence',
        'text': (
            'Prometheus and Grafana expose the same request, failure, failover and latency signals from the live drill. The metrics match the recovery timeline.'
        ),
    },
    {
        'id': '08-return',
        'title': 'Normal service restored',
        'text': (
            'That is the recovery loop: healthy traffic, a visible failure, automatic failover, controlled probes, and verified return to normal service. Availability was preserved.'
        ),
    },
]


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            'ffprobe',
            '-v',
            'error',
            '-show_entries',
            'format=duration',
            '-of',
            'default=noprint_wrappers=1:nokey=1',
            str(path),
        ],
        text=True,
    )
    return float(out.strip())


async def synth_one(text: str, destination: Path) -> None:
    import edge_tts

    last_error: Exception | None = None
    for attempt in range(4):
        try:
            communicate = edge_tts.Communicate(text, VOICE, rate='+10%', pitch='-2Hz')
            await communicate.save(str(destination))
            if destination.exists() and destination.stat().st_size > 0:
                return
        except Exception as error:  # noqa: BLE001 - transient TTS network failures
            last_error = error
        if destination.exists():
            destination.unlink()
        await asyncio.sleep(2 + attempt)
    raise RuntimeError(f'narration failed for {destination.name}') from last_error


def synthesize() -> dict[str, float]:
    AUDIO.mkdir(parents=True, exist_ok=True)
    durations: dict[str, float] = {}
    for segment in SEGMENTS:
        destination = AUDIO / f"{segment['id']}.mp3"
        if not destination.exists() or destination.stat().st_size == 0:
            asyncio.run(synth_one(str(segment['text']), destination))
            print('narrated', destination.name)
        durations[str(segment['id'])] = probe_duration(destination)
    return durations


def audio_track(durations: dict[str, float]) -> tuple[Path, float]:
    inputs: list[str] = []
    filters: list[str] = []
    labels: list[str] = []
    for index, segment in enumerate(SEGMENTS):
        inputs.extend(['-i', str(AUDIO / f"{segment['id']}.mp3")])
        filters.append(
            f'[{index}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,apad=pad_dur=0.45[a{index}]'
        )
        labels.append(f'[a{index}]')
    output = BUILD / 'narration.m4a'
    filter_complex = ';'.join(filters) + ';' + ''.join(labels) + f'concat=n={len(labels)}:v=0:a=1[out]'
    subprocess.run(
        [
            'ffmpeg',
            '-y',
            *inputs,
            '-filter_complex',
            filter_complex,
            '-map',
            '[out]',
            '-c:a',
            'aac',
            '-b:a',
            '160k',
            str(output),
        ],
        check=True,
    )
    return output, sum(durations.values()) + 0.45 * len(SEGMENTS)


def published_clock(value: str, offset: float) -> str:
    minutes, seconds = (int(part) for part in value.split(':'))
    total = max(0, minutes * 60 + seconds - int(offset))
    return f'{total // 60:02d}:{total % 60:02d}'


def api(method: str, path: str, **kwargs: Any) -> Any:
    with httpx.Client(base_url=BASE, timeout=30.0) as client:
        response = client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()


def snapshot() -> dict[str, Any]:
    return api('GET', '/api/admin/providers', headers=ADMIN)


def breaker(name: str = 'mock-primary') -> dict[str, Any]:
    payload = api('GET', '/api/admin/breakers', headers=ADMIN)
    return payload['breakers'][name]


def clear_demo_state() -> None:
    subprocess.run(
        ['docker', 'compose', 'exec', '-T', 'redis', 'redis-cli', 'DEL', 'shg:health:samples:mock-primary'],
        cwd=ROOT,
        check=False,
        stdout=subprocess.DEVNULL,
    )
    for name in ('mock-primary', 'mock-secondary', 'mock-tertiary'):
        api('DELETE', f'/internal/chaos/{name}', headers=CHAOS)
        api('POST', f'/api/admin/breakers/{name}/reset', headers=ADMIN)


def chat(prompt: str) -> dict[str, Any]:
    started = time.perf_counter()
    with httpx.Client(base_url=BASE, timeout=30.0) as client:
        response = client.post(
            '/v1/chat/completions',
            headers=AUTH,
            json={
                'model': 'smart-chat',
                'messages': [{'role': 'user', 'content': prompt}],
                'temperature': 0.2,
                'max_tokens': 40,
                'feature': 'recovery-drill',
                'request_class': 'interactive',
            },
        )
    payload = response.json()
    metadata = payload.get('gateway', {})
    return {
        'ok': response.status_code == 200,
        'status': response.status_code,
        'provider': metadata.get('provider'),
        'class': metadata.get('request_class'),
        'feature': metadata.get('feature'),
        'failovers': metadata.get('failovers'),
        'attempts': metadata.get('attempts'),
        'reason': metadata.get('routing_reason'),
        'ms': round((time.perf_counter() - started) * 1000, 1),
    }


HUD = """
<div id="drill-hud" style="position:fixed;right:18px;bottom:18px;z-index:2147483647;width:390px;background:rgba(9,14,26,.94);color:#e5edff;border:1px solid #35507a;border-radius:12px;padding:14px 16px;font:13px/1.45 ui-monospace,SFMono-Regular,Consolas,monospace;box-shadow:0 12px 40px rgba(0,0,0,.45)">
  <div style="display:flex;justify-content:space-between;color:#7dd3fc;font-weight:700;letter-spacing:.06em"><span>RECOVERY DRILL</span><span id="drill-clock">00:00</span></div>
  <div id="drill-phase" style="font-size:15px;font-weight:700;margin:6px 0 10px;color:#f8fafc"></div>
  <div id="drill-state"></div>
  <div id="drill-feed" style="margin-top:10px;border-top:1px solid #253652;padding-top:8px;color:#94a3b8"></div>
</div>
"""


def install_hud(page) -> None:
    page.evaluate("html => { if (!document.getElementById('drill-hud')) document.body.insertAdjacentHTML('beforeend', html); }", HUD)


def update_hud(page, clock: str, phase: str, state: dict[str, Any], feed: str = '') -> None:
    install_hud(page)
    page.evaluate(
        "d => {"
        "document.getElementById('drill-clock').textContent = d.clock;"
        "document.getElementById('drill-phase').textContent = d.phase;"
        "document.getElementById('drill-state').innerHTML = d.state;"
        "document.getElementById('drill-feed').textContent = d.feed;"
        "}",
        {'clock': clock, 'phase': phase, 'state': state, 'feed': feed},
    )


def state_html(snap: dict[str, Any]) -> str:
    breaker_data = snap['breaker']
    health = snap['health']
    error_rate = breaker_data.get('opened_error_rate')
    error_text = f"{100 * error_rate:.0f}%" if error_rate is not None else (f"{100 * health['error_rate']:.0f}%" if health.get('error_rate') is not None else '—')
    p95 = f"{health['p95_ms']:.0f} ms" if health.get('p95_ms') is not None else '—'
    reason = breaker_data.get('open_reason') or '—'
    probes = f"{breaker_data.get('probe_successes', 0)}/{breaker_data.get('required_probes', 0)}"
    return (
        f"<div style='color:#fbbf24;font-weight:700'>STATE {str(breaker_data['state']).upper()}</div>"
        f"<div>errors {error_text} · p95 {p95} · samples {health.get('sample_count', 0)}</div>"
        f"<div>reason {reason}</div>"
        f"<div>probes {probes} · cooldown {breaker_data.get('cooldown_remaining_ms', 0) / 1000:.1f}s</div>"
    )


def pick(snap: dict[str, Any]) -> dict[str, Any]:
    return next(item for item in snap['providers'] if item['name'] == 'mock-primary')


def grafana_storage_state(browser: Any) -> dict[str, Any] | None:
    """Pre-authenticate Grafana before recording so its panels appear promptly."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.goto(GRAFANA + '/login', wait_until='domcontentloaded', timeout=20_000)
        page.fill('input[name="user"]', GRAFANA_USER)
        page.fill('input[name="password"]', GRAFANA_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_timeout(2_000)
        return context.storage_state()
    except Exception:
        return None
    finally:
        context.close()


def capture(durations: dict[str, float]) -> tuple[Path, dict[str, Any]]:
    from playwright.sync_api import sync_playwright

    BUILD.mkdir(parents=True, exist_ok=True)
    video_dir = BUILD / 'video'
    if video_dir.exists():
        shutil.rmtree(video_dir)
    video_dir.mkdir(parents=True)
    evidence: dict[str, Any] = {'segments': [], 'requests': [], 'interactions': []}
    clear_demo_state()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        grafana_state = grafana_storage_state(browser)
        context = browser.new_context(
            viewport={'width': 1280, 'height': 720},
            device_scale_factor=1,
            record_video_dir=str(video_dir),
            record_video_size={'width': 1280, 'height': 720},
            storage_state=grafana_state,
        )
        context.add_init_script(
            "(() => {"
            f"sessionStorage.setItem('shg.admin-key', {json.dumps(ADMIN_KEY)});"
            f"sessionStorage.setItem('shg.api-key', {json.dumps(API_KEY)});"
            f"sessionStorage.setItem('shg.chaos-key', {json.dumps(CHAOS_KEY)});"
            "})()"
        )
        context.add_init_script(POINTER_SCRIPT)
        # Warm Grafana's assets and session in this context before the recorded
        # page exists, so the final dashboard transition does not open on a
        # blank frame while the browser fetches the application bundle.
        warm_page = context.new_page()
        try:
            warm_page.goto(
                GRAFANA + '/d/shg-overview?orgId=1&from=now-30m&to=now&refresh=10s',
                wait_until='domcontentloaded',
                timeout=30_000,
            )
            warm_page.wait_for_selector('text=Requests / minute', timeout=30_000)
            warm_page.wait_for_timeout(1_500)
        except Exception:
            pass
        finally:
            warm_page.close()
        # Warm the homepage only on a fresh stack. Rebuilds should not inflate the
        # published totals, and the live database already supplies a populated
        # overview when it has real traffic.
        before = api('GET', '/api/admin/overview', headers=ADMIN, params={'window_minutes': 60})['totals']
        baseline: list[dict[str, Any]] = []
        if before['requests'] < 40:
            for index in range(28):
                result = chat(f'Recovery drill homepage baseline {index + 1}')
                baseline.append(result)
                evidence['requests'].append(result)
        evidence['baseline_requests'] = baseline
        # Start the recorded threshold crossing with a fresh rolling-health
        # window. The homepage traffic is retained, but the drill's failure
        # ratio is measured from the start of the recorded incident.
        subprocess.run(
            ['docker', 'compose', 'exec', '-T', 'redis', 'redis-cli', 'DEL', 'shg:health:samples:mock-primary'],
            cwd=ROOT,
            check=False,
            stdout=subprocess.DEVNULL,
        )

        page = context.new_page()
        page.set_default_timeout(30_000)
        start = time.monotonic()

        def clock() -> str:
            elapsed = max(0, int(time.monotonic() - start))
            return f'{elapsed // 60:02d}:{elapsed % 60:02d}'

        def wait_until(seconds: float) -> None:
            remaining = seconds - (time.monotonic() - start)
            if remaining > 0:
                page.wait_for_timeout(int(remaining * 1000))

        def click_control(locator: Any, label: str) -> bool:
            """Move the visible pointer to a real control and click it."""
            try:
                locator.scroll_into_view_if_needed(timeout=5_000)
                box = locator.bounding_box(timeout=5_000)
                if not box:
                    return False
                x = box['x'] + box['width'] / 2
                y = box['y'] + box['height'] / 2
                page.mouse.move(x, y, steps=24)
                page.wait_for_timeout(260)
                page.mouse.click(x, y)
                evidence['interactions'].append({'label': label, 'clock': clock(), 'x': round(x), 'y': round(y)})
                page.wait_for_timeout(500)
                return True
            except Exception as error:  # The recording must not fail on a cosmetic control.
                evidence['interactions'].append({'label': label, 'clock': clock(), 'error': str(error)[:160]})
                return False

        def scroll_page(steps: int, label: str) -> None:
            """Scroll the live page to an edge with the visible pointer."""
            direction = 1 if steps > 0 else -1
            page.mouse.move(900, 380, steps=1)
            for _ in range(abs(steps)):
                page.mouse.wheel(0, 120 * direction)
                page.wait_for_timeout(100)
                at_edge = page.evaluate(
                    """(dir) => dir > 0
                        ? window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2
                        : window.scrollY <= 2""",
                    direction,
                )
                if at_edge:
                    break
            evidence['interactions'].append({'label': label, 'clock': clock(), 'steps': steps})

        segment_ends: list[float] = []
        cursor = 0.0
        for segment in SEGMENTS:
            cursor += durations[str(segment['id'])] + 0.45
            segment_ends.append(cursor)

        # 1. Open on the genuine homepage, then enter the breaker lab through
        # the sidebar. This establishes the application layout and a healthy
        # gateway before the drill begins.
        page.goto(BASE + '/dashboard', wait_until='domcontentloaded')
        page.wait_for_selector('text=Routing that recovers itself.')
        wait_until(1.2)
        snap = pick(snapshot())
        overview0 = api('GET', '/api/admin/overview', headers=ADMIN, params={'window_minutes': 60})['totals']
        install_hud(page)
        update_hud(
            page, clock(), '01 · Healthy gateway',
            f"<div>all breakers closed · provider health {snap['health']['status']}</div><div>ranked fleet · automatic failover armed</div>",
            f"overview: {overview0['requests']} requests · {100 * overview0['success_rate']:.1f}% success · {overview0['failovers']} failovers",
        )
        click_control(page.locator('button:has-text("Refresh")').first, 'Refresh overview')
        scroll_page(20, 'Scroll overview to lower panels')
        page.wait_for_timeout(1_400)
        scroll_page(-20, 'Return overview to top')
        wait_until(segment_ends[0] - 1.3)
        if not click_control(page.locator('a[href="/dashboard/breakers"]').first, 'Open Breakers'):
            page.goto(BASE + '/dashboard/breakers', wait_until='domcontentloaded')
        page.wait_for_selector('text=Fail fast. Probe carefully.')
        wait_until(segment_ends[0])
        evidence['healthy'] = {'breaker': snap['breaker'], 'health': snap['health']}
        evidence['segments'].append({'id': '01-home', 'clock': clock(), 'title': SEGMENTS[0]['title']})

        # 2. Failure crosses threshold.
        api('POST', '/internal/chaos', headers=CHAOS, json={
            'provider': 'mock-primary', 'mode': 'server_error', 'rate': 1.0,
            'duration_seconds': 180, 'latency_ms': 700,
        })
        failures = 0
        opened: dict[str, Any] | None = None
        while time.monotonic() - start < segment_ends[1] - 1.0:
            result = chat(f'Recovery drill failure probe {failures + 1}')
            failures += 1
            evidence['requests'].append(result)
            snap = pick(snapshot())
            feed = f"last: {result['status']} via {result['provider']} · failovers {result['failovers']} · {result['ms']:.0f} ms"
            update_hud(page, clock(), '02 · Controlled primary failure', state_html(snap), feed)
            if snap['breaker']['state'] == 'open':
                opened = snap
                break
            page.wait_for_timeout(250)
        if opened is None:
            opened = pick(snapshot())
        # Two requests immediately after the open prove that traffic stays
        # available while the breaker excludes the primary.
        failover_requests: list[dict[str, Any]] = []
        for index in range(2):
            result = chat(f'Recovery drill open-breaker failover {index + 1}')
            failover_requests.append(result)
            evidence['requests'].append(result)
            snap = pick(snapshot())
            route_note = f"failovers {result['failovers']}" if result['failovers'] else 'open-breaker route'
            update_hud(page, clock(), '02 · Breaker open · failover', state_html(snap), f"open: {result['status']} via {result['provider']} · {route_note} · {result['ms']:.0f} ms")
            page.wait_for_timeout(500)
        evidence['failover_requests'] = failover_requests
        evidence['opened'] = {'breaker': opened['breaker'], 'health': opened['health'], 'requests': failures}
        evidence['segments'].append({'id': '02-threshold', 'clock': clock(), 'title': SEGMENTS[1]['title']})
        wait_until(segment_ends[1])

        # 3. Prove the fallback in the ledger while the breaker is open. The
        # requests themselves were measured during the open transition.
        if not click_control(page.locator('a[href="/dashboard/requests"]').first, 'Open Requests ledger'):
            page.goto(BASE + '/dashboard/requests', wait_until='domcontentloaded')
        page.wait_for_selector('text=Every attempt, accounted for.')
        feature_filter = page.locator('#feature')
        feature_filter.scroll_into_view_if_needed()
        feature_filter.fill('recovery-drill')
        page.wait_for_timeout(900)
        snap = pick(snapshot())
        install_hud(page)
        update_hud(
            page, clock(), '03 · Failover preserved',
            state_html(snap),
            'ledger filtered to recovery-drill · measured secondary completions',
        )
        scroll_page(20, 'Scroll the request ledger to the lower rows')
        page.wait_for_timeout(1_500)
        scroll_page(-20, 'Return the request ledger to its filters')
        wait_until(segment_ends[2])
        evidence['segments'].append({'id': '03-failover', 'clock': clock(), 'title': SEGMENTS[2]['title']})

        # 4. Clear fault, wait cooldown, send one probe.
        if not click_control(page.locator('a[href="/dashboard/breakers"]').first, 'Open Breakers'):
            page.goto(BASE + '/dashboard/breakers', wait_until='domcontentloaded')
        page.wait_for_selector('text=Fail fast. Probe carefully.')
        api('DELETE', '/internal/chaos/mock-primary', headers=CHAOS)
        snap = pick(snapshot())
        update_hud(page, clock(), '04 · Fault cleared · cooldown', state_html(snap), 'waiting for cooldown; probes not yet admitted')
        scroll_page(20, 'Scroll breakers through the full card grid')
        page.wait_for_timeout(1_300)
        scroll_page(-20, 'Return breakers to the probe controls')
        while True:
            snap = pick(snapshot())
            cooldown = snap['breaker'].get('cooldown_remaining_ms', 0)
            update_hud(page, clock(), '04 · Fault cleared · cooldown', state_html(snap), f'cooldown remaining {cooldown / 1000:.1f}s')
            if cooldown <= 0:
                break
            page.wait_for_timeout(700)
        first = chat('Recovery drill half-open probe one')
        evidence['requests'].append(first)
        snap = pick(snapshot())
        evidence['probe_one'] = {'breaker': snap['breaker'], 'health': snap['health'], 'response': first}
        update_hud(page, clock(), '04 · First probe admitted', state_html(snap), f"probe 1: {first['status']} via {first['provider']} · {first['ms']:.0f} ms")
        wait_until(segment_ends[3])
        evidence['segments'].append({'id': '04-half-open', 'clock': clock(), 'title': SEGMENTS[3]['title']})

        # 5. Second successful probe closes.
        second = chat('Recovery drill half-open probe two')
        evidence['requests'].append(second)
        snap = pick(snapshot())
        evidence['closed'] = {'breaker': snap['breaker'], 'health': snap['health'], 'response': second}
        update_hud(page, clock(), '05 · Second probe succeeds · closed', state_html(snap), f"probe 2: {second['status']} via {second['provider']} · cooldown reset")
        # Send a short burst of genuine primary traffic so the rolling error
        # ratio ages below the 20% degraded threshold before the closing view.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=8) as pool:
            returned = list(pool.map(lambda index: chat(f'Recovery drill restored traffic {index + 1}'), range(54)))
        evidence['requests'].extend(returned)
        snap = pick(snapshot())
        served = sum(1 for item in returned if item['ok'])
        update_hud(page, clock(), '05 · Closed · traffic returned', state_html(snap), f"restored traffic: {served}/{len(returned)} successes · primary health {snap['health']['status']}")
        evidence['returned_providers'] = [item['provider'] for item in returned]
        wait_until(segment_ends[4])
        evidence['segments'].append({'id': '05-closed', 'clock': clock(), 'title': SEGMENTS[4]['title']})

        # 6. Ledger detail, reached through real dashboard controls. Select a
        # request that actually failed over, not the latest healthy return call.
        rows = api(
            'GET', '/api/admin/requests', headers=ADMIN,
            params={'feature': 'recovery-drill', 'provider': 'mock-secondary', 'limit': 50},
        )['items']
        selected = next((item for item in rows if item.get('failover_count')), rows[0])
        request_id = selected['id']
        click_control(page.locator('a[href="/dashboard/requests"]').first, 'Open Requests')
        page.wait_for_selector('text=Every attempt, accounted for.')
        feature_filter = page.locator('#feature')
        feature_filter.scroll_into_view_if_needed()
        feature_filter.fill('recovery-drill')
        page.wait_for_timeout(700)
        click_control(page.locator('#provider'), 'Filter to secondary provider')
        page.locator('#provider').select_option('mock-secondary')
        page.wait_for_timeout(700)
        detail_link = page.locator('tbody tr a').first
        if not click_control(detail_link, 'Drill into failover request'):
            page.goto(BASE + f'/dashboard/requests/{request_id}', wait_until='domcontentloaded')
        page.wait_for_selector('text=Attempt trace')
        install_hud(page)
        update_hud(page, clock(), '06 · Ledger preserves attribution', '<div>feature recovery-drill</div><div>class interactive · routing reason recorded</div><div>attempt trace: primary error → secondary success</div>', f'request {request_id[:12]}…')
        scroll_page(20, 'Scroll the request trace to the attempt details')
        page.wait_for_timeout(1_400)
        scroll_page(-20, 'Return the request trace to the top')
        wait_until(segment_ends[5])
        evidence['request_detail'] = {'id': request_id, **{key: selected.get(key) for key in ('feature', 'request_class', 'provider', 'routing_reason', 'failover_count', 'retry_count', 'cost_source')}}
        evidence['segments'].append({'id': '06-attribution', 'clock': clock(), 'title': SEGMENTS[5]['title']})

        # 7. Grafana evidence. The session was authenticated before recording,
        # so the dashboard loads while the narration still describes it.
        page.goto(GRAFANA + '/d/shg-overview?orgId=1&from=now-30m&to=now&refresh=10s', wait_until='domcontentloaded')
        page.wait_for_selector('text=Requests / minute', timeout=30_000)
        time_picker = page.locator('button[aria-label^="Time range selected"]').first
        if click_control(time_picker, 'Open Grafana time range'):
            click_control(page.get_by_text('Last 1 hour', exact=True).last, 'Set Grafana window to one hour')
        install_hud(page)
        update_hud(page, clock(), '07 · Metrics expose the same drill', '<div>Prometheus + Grafana</div><div>request rate · error ratio · failovers · p95 latency</div>', 'window: last 1 hour · refreshed from the live dashboard')
        scroll_page(15, 'Scroll Grafana through the full dashboard')
        page.wait_for_timeout(900)
        scroll_page(-15, 'Return Grafana to the KPI row')
        wait_until(segment_ends[6])
        evidence['segments'].append({'id': '07-metrics', 'clock': clock(), 'title': SEGMENTS[6]['title']})

        # 8. Return to the homepage and leave the viewer on the recovered state.
        page.goto(BASE + '/dashboard', wait_until='domcontentloaded')
        page.wait_for_selector('text=Routing that recovers itself.')
        page.wait_for_timeout(800)
        totals = api('GET', '/api/admin/overview', headers=ADMIN, params={'window_minutes': 60})['totals']
        snap = pick(snapshot())
        install_hud(page)
        update_hud(
            page, clock(), '08 · Normal service restored',
            f"<div>provider health {snap['health']['status']} · breaker {snap['breaker']['state']}</div><div>primary preferred again</div>",
            f"requests {totals['requests']} · success {100 * totals['success_rate']:.1f}% · failovers {totals['failovers']}",
        )
        click_control(page.locator('button:has-text("Refresh")').first, 'Refresh recovered overview')
        scroll_page(20, 'Scroll the recovered overview to the lower panels')
        page.wait_for_timeout(1_200)
        scroll_page(-20, 'Return the recovered overview to the KPI header')
        wait_until(segment_ends[7])
        evidence['segments'].append({'id': '08-return', 'clock': clock(), 'title': SEGMENTS[7]['title']})
        evidence['final'] = {'totals': totals, 'breaker': snap['breaker'], 'health': snap['health']}

        page.wait_for_timeout(1200)
        video = page.video
        context.close()
        if video is None:
            raise RuntimeError('no recording produced')
        source = Path(video.path())
        destination = BUILD / 'drill.webm'
        shutil.move(str(source), destination)
        browser.close()
    return destination, evidence


def cover_black_gaps(mp4: Path) -> None:
    """Replace short recorder-black frames with a still from the live UI.

    Chromium's screencast occasionally emits a black frame during a route
    change. The audio is continuous, so freeze the preceding frame over that
    interval instead of cutting the narration or leaving a blank flash.
    """
    probe = subprocess.run(
        [
            'ffmpeg', '-hide_banner', '-i', str(mp4),
            '-vf', 'blackdetect=d=0.35:pix_th=0.10', '-an', '-f', 'null', '-',
        ],
        capture_output=True,
        text=True,
    )
    gaps = [
        (float(start), float(end))
        for start, end in re.findall(r'black_start:([0-9.]+) black_end:([0-9.]+)', probe.stderr)
        if float(end) - float(start) >= 0.35
    ]
    if not gaps:
        return
    duration = float(
        subprocess.check_output(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(mp4)],
            text=True,
        ).strip()
    )
    still = BUILD / 'transition-still.jpg'
    first_start = max(0.0, gaps[0][0] - 0.25)
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'error', '-ss', f'{first_start:.3f}', '-i', str(mp4), '-frames:v', '1', '-q:v', '2', str(still)],
        check=True,
    )
    filters: list[str] = []
    previous = '[1:v]'
    for index, (start, end) in enumerate(gaps):
        label = f'[v{index}]'
        filters.append(
            f"{previous}[0:v]overlay=enable='between(t,{max(0.0, start - 0.03):.3f},{end + 0.03:.3f})'{label}"
        )
        previous = label
    covered = mp4.with_name('demo-recovery-covered.mp4')
    subprocess.run(
        [
            'ffmpeg', '-y', '-loop', '1', '-framerate', '30', '-i', str(still), '-i', str(mp4),
            '-filter_complex', ';'.join(filters),
            '-map', previous, '-map', '1:a',
            '-c:v', 'libx264', '-preset', 'medium', '-crf', '25', '-pix_fmt', 'yuv420p',
            '-c:a', 'copy', '-t', f'{duration:.3f}', '-movflags', '+faststart', str(covered),
        ],
        check=True,
    )
    covered.replace(mp4)


def assemble(
    video: Path, narration: Path, audio_seconds: float, durations: dict[str, float], evidence: dict[str, Any] | None = None
) -> None:
    if evidence is None:
        evidence_path = OUT / 'demo-recovery-evidence.json'
        if evidence_path.exists():
            evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
    video_seconds = probe_duration(video)
    # Browser recording starts before the page paints, so the first second can
    # contain the login shell and the frontend's loading fallback. Drop that
    # pre-roll from the picture and the matching trailing silence from the
    # narration; the clock, transcript and interactions then start together.
    trim = PRE_ROLL
    target = audio_seconds - trim
    usable = max(0.0, video_seconds - trim)
    pad = max(0.0, target - usable)
    video_filter: list[str] = []
    if pad > 0.05:
        video_filter = ['-vf', f'tpad=stop_mode=clone:stop_duration={pad:.2f}']
    mp4 = OUT / 'demo-recovery.mp4'
    subprocess.run(
        [
            'ffmpeg', '-y', '-ss', f'{trim:.2f}', '-i', str(video), '-i', str(narration),
            *video_filter,
            '-map', '0:v', '-map', '1:a',
            '-c:v', 'libx264', '-preset', 'medium', '-crf', '25', '-pix_fmt', 'yuv420p',
            '-r', '30', '-c:a', 'aac', '-b:a', '128k', '-af', f'apad=whole_dur={target:.2f}',
            '-t', f'{target:.2f}', '-movflags', '+faststart', str(mp4),
        ],
        check=True,
    )
    cover_black_gaps(mp4)
    webm = OUT / 'demo-recovery.webm'
    subprocess.run(
        [
            'ffmpeg', '-y', '-i', str(mp4),
            '-c:v', 'libvpx-vp9', '-crf', '36', '-b:v', '0', '-row-mt', '1',
            '-c:a', 'libopus', '-b:a', '96k', str(webm),
        ],
        check=True,
    )
    poster = OUT / 'demo-recovery-poster.jpg'
    subprocess.run(
        ['ffmpeg', '-y', '-ss', '26', '-i', str(mp4), '-frames:v', '1', '-q:v', '2', str(poster)],
        check=True,
    )
    transcript = OUT / 'demo-recovery-transcript.md'
    cursor = 0.0
    lines = [
        '# Recovery drill transcript',
        '',
        'Narration and on-screen events from the interactive v1.2.0 recovery drill. The recording opens on the live operations overview, uses a visible pointer and real dashboard clicks, and ends on the recovered homepage. Timestamps are offsets in the published video.',
        '',
    ]
    for segment in SEGMENTS:
        seconds = durations[str(segment['id'])]
        stamp = f'{int(cursor) // 60:02d}:{int(cursor) % 60:02d}'
        lines.extend([f'## [{stamp}] {segment["title"]}', '', str(segment['text']), ''])
        cursor += seconds + 0.45
    lines.extend([
        '## Evidence',
        '',
        'The recorder collected live breaker, health and request snapshots while the video was running. They are saved in `docs/demo-recovery-evidence.json`; no values in this transcript are illustrative.',
        '',
    ])
    if evidence and evidence.get('interactions'):
        lines.extend(['## Visible dashboard interactions', ''])
        for item in evidence['interactions']:
            if item.get('error'):
                continue
            lines.append(f"- {item['clock']} — {item['label']}")
        lines.append('')
    transcript.write_text('\n'.join(lines), encoding='utf-8', newline='\n')
    print('wrote', mp4, f'{mp4.stat().st_size / 1_000_000:.1f} MB')
    print('wrote', webm, f'{webm.stat().st_size / 1_000_000:.1f} MB')
    print('wrote', poster)
    print('wrote', transcript)


def main() -> None:
    durations = synthesize()
    total = sum(durations.values()) + 0.45 * len(SEGMENTS)
    print('narration seconds', round(total, 1))
    if '--audio-only' in os.sys.argv:
        for segment in SEGMENTS:
            print(segment['id'], round(durations[str(segment['id'])], 2))
        return
    narration, audio_seconds = audio_track(durations)
    if '--assemble-only' in os.sys.argv:
        print('assembling existing recording')
        assemble(BUILD / 'drill.webm', narration, audio_seconds, durations)
        return
    video, evidence = capture(durations)
    for item in evidence.get('interactions', []):
        item['clock'] = published_clock(str(item['clock']), PRE_ROLL)
    (OUT / 'demo-recovery-evidence.json').write_text(
        json.dumps(evidence, indent=2), encoding='utf-8', newline='\n'
    )
    if '--capture-only' in os.sys.argv:
        return
    assemble(video, narration, audio_seconds, durations, evidence)


if __name__ == '__main__':
    main()
