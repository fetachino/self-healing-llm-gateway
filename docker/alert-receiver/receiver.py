"""Minimal Alertmanager webhook receiver used by the local delivery drill."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get("RECEIVER_DATA", "/data/alerts.jsonl"))
MAX_MEMORY = 500
_lock = threading.Lock()
_alerts: list[dict[str, object]] = []


class Handler(BaseHTTPRequestHandler):
    server_version = "shg-alert-receiver/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path == "/healthz":
            self._json(200, {"status": "ok", "received": len(_alerts)})
            return
        if self.path in ("/alerts", "/critical"):
            with _lock:
                selected = [item for item in _alerts if item["path"] == self.path]
            self._json(200, {"count": len(selected), "alerts": selected[-MAX_MEMORY:]})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path == "/reset":
            with _lock:
                _alerts.clear()
                DATA.parent.mkdir(parents=True, exist_ok=True)
                DATA.write_text("", encoding="utf-8")
            self._json(200, {"status": "reset"})
            return
        if self.path not in ("/alerts", "/critical"):
            self._json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid_json"})
            return
        record = {
            "received_at": datetime.now(UTC).isoformat(),
            "path": self.path,
            "payload": payload,
        }
        with _lock:
            _alerts.append(record)
            if len(_alerts) > MAX_MEMORY:
                del _alerts[: len(_alerts) - MAX_MEMORY]
            DATA.parent.mkdir(parents=True, exist_ok=True)
            with DATA.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
        self._json(200, {"status": "accepted", "received": len(_alerts)})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.serve_forever()
