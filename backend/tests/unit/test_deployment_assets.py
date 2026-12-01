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


def test_prometheus_loads_alert_rules() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./docker/prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro" in compose
    config = (ROOT / "docker" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    assert "/etc/prometheus/alerts.yml" in config
    rules = (ROOT / "docker" / "prometheus" / "alerts.yml").read_text(encoding="utf-8")
    for alert in (
        "SHGHighErrorRatio",
        "SHGProviderCircuitOpen",
        "SHGHighP95Latency",
        "SHGBudgetRejections",
        "SHGQueueBacklog",
        "SHGNoSuccessfulRequests",
    ):
        assert f"alert: {alert}" in rules


def test_frontend_uses_unprivileged_nginx() -> None:
    dockerfile = (ROOT / "docker" / "frontend.Dockerfile").read_text(encoding="utf-8")
    nginx = (ROOT / "docker" / "nginx.conf").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "FROM nginxinc/nginx-unprivileged:1.27-alpine" in dockerfile
    assert "EXPOSE 8080" in dockerfile
    assert "listen 8080;" in nginx
    assert "${SHG_FRONTEND_PORT:-3000}:8080" in compose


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


def test_local_ha_reference_stack_is_private_and_health_checked() -> None:
    compose = (ROOT / "deploy" / "ha" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "name: shg-ha" in compose
    assert "127.0.0.1:${SHG_HA_TLS_PORT:-8443}:8443" in compose
    assert "127.0.0.1:${SHG_HA_STATS_PORT:-8404}:8404" in compose
    assert '"8443:8443"' not in compose
    for node in ("gateway-a", "gateway-b"):
        assert f"SHG_NODE_NAME: {node}" in compose
    assert compose.count("http://127.0.0.1:8000/readyz") == 2
    assert "condition: service_healthy" in compose

    haproxy = (ROOT / "deploy" / "ha" / "haproxy.cfg").read_text(encoding="utf-8")
    assert "bind *:8443 ssl crt /usr/local/etc/haproxy/certs/server.pem" in haproxy
    assert "option httpchk GET /readyz" in haproxy
    assert "http-check expect status 200" in haproxy
    assert "server gateway-a gateway-a:8000 check" in haproxy
    assert "server gateway-b gateway-b:8000 check" in haproxy


def test_ha_load_balancers_use_readiness_for_gateways() -> None:
    for relative in (
        "deploy/ha/haproxy.cfg",
        "deploy/ha/replicated/haproxy.cfg",
        "deploy/ha/distributed/deploy.py",
    ):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert "option httpchk GET /readyz" in text, relative
        assert "option httpchk GET /healthz" not in text, relative


def test_distributed_fence_requires_host_pid() -> None:
    deploy = (ROOT / "deploy" / "ha" / "distributed" / "deploy.py").read_text(encoding="utf-8")
    assert "{{.State.Running}}|{{.HostConfig.PidMode}}" in deploy
    assert 'state != "true|host"' in deploy


def test_local_certificate_script_creates_ignored_pem() -> None:
    script = (ROOT / "deploy" / "ha" / "generate-certs.ps1").read_text(encoding="utf-8")
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "alpine/openssl" in script
    assert "server.pem" in script
    assert "-days 30" in script
    assert "deploy/ha/certs/" in ignore


def test_alertmanager_routes_critical_separately_and_suppression_is_explicit() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"127.0.0.1:${SHG_ALERTMANAGER_PORT:-9093}:9093"' in compose
    assert "--web.external-url=http://127.0.0.1:${SHG_ALERTMANAGER_PORT:-9093}" in compose
    config = (ROOT / "docker" / "alertmanager" / "alertmanager.yml").read_text(encoding="utf-8")
    assert 'severity="critical"' in config
    assert "receiver: critical" in config
    assert "receiver: default" in config
    assert "url: http://alert-receiver:8080/alerts" in config
    assert "send_resolved: true" in config
    # Local drill needs every warning delivered; indiscriminate inhibition would
    # hide five of the six rules, so suppression is exercised with a silence.
    assert "inhibit_rules:" not in config
    receiver = (ROOT / "docker" / "alert-receiver" / "receiver.py").read_text(encoding="utf-8")
    for route in ('"/critical"', '"/alerts"', '"/healthz"', '"/reset"'):
        assert route in receiver
