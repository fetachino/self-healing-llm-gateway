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


def test_metrics_token_is_required_and_forwarded() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SHG_METRICS_TOKEN: ${SHG_METRICS_TOKEN:?set SHG_METRICS_TOKEN in .env}" in compose
    assert "/etc/prometheus/entrypoint.sh" in compose
    entrypoint = (ROOT / "docker" / "prometheus" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "credentials_file: /tmp/metrics-token" in entrypoint
    assert 'exec /bin/prometheus --config.file="$config" "$@"' in entrypoint


def test_compose_has_no_weak_default_secrets_or_resource_bypass() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD:-gateway" not in compose
    assert "GRAFANA_ADMIN_PASSWORD:-change-me" not in compose
    assert "SHG_METRICS_TOKEN:-" not in compose
    assert "no-new-privileges:true" in compose
    assert "stop_grace_period: 40s" in compose
    assert "/etc/grafana/entrypoint.sh" in compose
    grafana_guard = (ROOT / "docker" / "grafana" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "CHANGE_ME*" in grafana_guard
    assert 'exec /run.sh "$@"' in grafana_guard
    for service in ("postgres", "redis", "backend", "frontend", "prometheus", "grafana"):
        assert f"  {service}:" in compose
