"""Deployment-level checks for network exposure and scrape authentication."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_metrics_is_not_published_through_nginx() -> None:
    nginx = (ROOT / "docker" / "nginx.conf").read_text(encoding="utf-8")
    assert "location = /metrics" not in nginx
    assert "/metrics" not in nginx


def test_backend_and_monitoring_ports_bind_loopback() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"127.0.0.1:${SHG_BACKEND_PORT:-8000}:8000"' in compose
    assert '"127.0.0.1:${SHG_PROMETHEUS_PORT:-9090}:9090"' in compose
    assert '"127.0.0.1:${SHG_GRAFANA_PORT:-3001}:3000"' in compose
    assert '"8000:8000"' not in compose
    assert '"9090:9090"' not in compose


def test_prometheus_forwards_an_optional_metrics_token() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SHG_METRICS_TOKEN: ${SHG_METRICS_TOKEN:-}" in compose
    assert "/etc/prometheus/entrypoint.sh" in compose
    entrypoint = (ROOT / "docker" / "prometheus" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "credentials_file: /tmp/metrics-token" in entrypoint
    assert 'exec /bin/prometheus --config.file="$config" "$@"' in entrypoint
