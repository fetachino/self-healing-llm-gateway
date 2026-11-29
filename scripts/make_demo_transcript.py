"""Generate docs/demo-transcript.md from the scene narration and rendered durations."""

from __future__ import annotations

import subprocess
from pathlib import Path

root = Path(__file__).resolve().parents[1]

import build_demo_video as demo  # noqa: E402  (script directory is on sys.path when run directly)


def duration(path: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
    )
    return float(out.strip())


def stamp(seconds: float) -> str:
    minutes, remaining = divmod(int(seconds), 60)
    return f"{minutes:02d}:{remaining:02d}"


scenes = []
elapsed = 0.0
for scene in demo.SCENES:
    scene_id = str(scene["id"])
    seconds = duration(root / "docs" / "demo-build" / "scenes" / f"{scene_id}.mp4")
    scenes.append((scene_id, elapsed, scene["narration"]))
    elapsed += seconds

total = duration(root / "docs" / "demo-walkthrough.mp4")
lines = [
    "# Demo walkthrough transcript",
    "",
    "Narrated walkthrough of the live dashboard. The voice track is synthetic (Microsoft Edge TTS, `en-US-AndrewNeural`); the screen recording is the Compose stack with deterministic mock providers. No paid model API is called, and every cost shown is an estimate.",
    "",
    f"Video: `docs/demo-walkthrough.mp4` (H.264/AAC, 1280x720, {stamp(total)}), `docs/demo-walkthrough.webm` (VP9/Opus). Poster: `docs/demo-poster.jpg`.",
    "",
    "| Start | Scene |",
    "| --- | --- |",
]
for index, (scene_id, start, _) in enumerate(scenes, start=1):
    title = scene_id.split("-", 1)[1].replace("-", " ").title()
    lines.append(f"| [{stamp(start)}](#scene-{index:02d}) | {index:02d}. {title} |")

for index, (scene_id, start, narration) in enumerate(scenes, start=1):
    title = scene_id.split("-", 1)[1].replace("-", " ").title()
    lines.extend(["", f'<a id="scene-{index:02d}"></a>', "", f"## {stamp(start)} - {index:02d}. {title}", "", f"> {narration}", ""])

lines.extend([
    "---",
    "",
    "## Production notes",
    "",
    "- The demo uses the seeded `mock-fast`, `mock-primary`, and `mock-secondary` deployments. They are deterministic test providers, not hosted models.",
    "- The request ledger, queue, breaker transitions, audit log, and Grafana panels read the same PostgreSQL and Redis state used by the gateway.",
    "- Cost figures are gateway estimates or provider-reported values, not invoices. The mock prices exist only to exercise accounting.",
    "- Rebuild with `backend/.venv/Scripts/python.exe scripts/build_demo_video.py`; regenerate this transcript with `backend/.venv/Scripts/python.exe scripts/make_demo_transcript.py` when narration or scene duration changes.",
])

(root / "docs" / "demo-transcript.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
print("wrote", root / "docs" / "demo-transcript.md")