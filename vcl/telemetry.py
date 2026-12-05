"""Logging, tracing and metrics shared by every service.

- Logs: one JSON object per line on stdout. In Kubernetes the node agent
  (Datadog Agent, Azure Monitor agent, Fluent Bit...) ships stdout, so the
  app never blocks on a log backend.
- Traces: OpenTelemetry. Exported over OTLP only when
  OTEL_EXPORTER_OTLP_ENDPOINT is set (Jaeger locally; Azure Monitor /
  Datadog later). Otherwise the tracer is a no-op.
- Metrics: Prometheus text format (scraped by Prometheus locally, Azure
  Managed Prometheus or the Datadog Agent in the cloud).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time

from opentelemetry import trace
from opentelemetry.propagate import extract, inject

SERVICE_NAME = os.getenv("SERVICE_NAME", "vcl")
LATENCY_BUCKETS = (0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0)


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(time.time(), 3),
            "level": record.levelname.lower(),
            "service": SERVICE_NAME,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if extra:
            payload.update(extra)
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            payload["trace_id"] = format(span.trace_id, "032x")
        return json.dumps(payload, separators=(",", ":"))


def setup(service_name: str) -> logging.Logger:
    """Configure JSON logging and (optionally) OTLP tracing for a service."""
    global SERVICE_NAME
    SERVICE_NAME = service_name
    os.environ.setdefault("OTEL_SERVICE_NAME", service_name)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        # Batch + async export: tracing must never add latency to a turn.
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
    return logging.getLogger(service_name)


def log_event(logger: logging.Logger, event: str, **fields) -> None:
    """Structured event, e.g. log_event(log, "turn.completed", turn_id=..., eos_to_first_audio_ms=...)."""
    logger.info(event, extra={"fields": {"event": event, **fields}})


def tracer():
    return trace.get_tracer(SERVICE_NAME)


def inject_headers() -> dict:
    """W3C traceparent headers for the current span (HTTP headers or gRPC metadata)."""
    carrier: dict = {}
    inject(carrier)
    return carrier


def extract_context(carrier) -> object:
    return extract(dict(carrier))
