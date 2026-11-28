"""Optional OpenTelemetry tracing. Disabled unless SHG_OTEL_ENABLED is true."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from app.config import get_settings

log = logging.getLogger(__name__)


def configure_telemetry(app: FastAPI) -> bool:
    settings = get_settings()
    if not settings.otel_enabled:
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning("OpenTelemetry is enabled but instrumentation packages are not installed")
        return False
    resource = Resource.create(
        {"service.name": settings.otel_service_name, "service.version": settings.version}
    )
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=f"{settings.otel_endpoint.rstrip('/')}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="/metrics,/healthz,/readyz")
    log.info("OpenTelemetry tracing enabled", extra={"extra_fields": {"endpoint": settings.otel_endpoint}})
    return True
