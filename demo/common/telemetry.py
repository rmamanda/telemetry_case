"""Shared telemetry wiring.

In a real platform this is the internal library every team installs with one line.
It gives each service the same tracing setup, the same JSON logs (always carrying
trace_id and span_id) and a validated way to emit product events.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_schema_cache: dict | None = None


def setup(service_name: str, team: str) -> trace.Tracer:
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.owner": team,
            "deployment.environment": "demo",
        }
    )
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)

    metric_exporter = OTLPMetricExporter(endpoint=endpoint, insecure=True)
    reader = PeriodicExportingMetricReader(metric_exporter, export_interval_millis=5000)
    seconds_buckets = ExplicitBucketHistogramAggregation([1, 2, 5, 10, 20, 30, 45, 60, 90, 120, 300])
    views = [
        View(instrument_name="reco.feature.age", aggregation=seconds_buckets),
        View(instrument_name="pipeline.feature.lag", aggregation=seconds_buckets),
    ]
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader], views=views))

    _configure_logging(service_name)
    return trace.get_tracer(service_name)


class _JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        span_ctx = trace.get_current_span().get_span_context()
        if span_ctx.is_valid:
            payload["trace_id"] = format(span_ctx.trace_id, "032x")
            payload["span_id"] = format(span_ctx.span_id, "016x")
        payload.update(getattr(record, "fields", {}))
        return json.dumps(payload, default=str)


def _configure_logging(service_name: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter(service_name))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def pseudonymize(raw_id: str) -> str:
    """Keyed hash. Destroying or rotating PSEUDO_KEY breaks the link to the person."""
    key = os.getenv("PSEUDO_KEY", "demo-only-key").encode()
    return hmac.new(key, raw_id.encode(), hashlib.sha256).hexdigest()[:16]


def _schema() -> dict:
    global _schema_cache
    if _schema_cache is None:
        path = Path(os.getenv("EVENT_SCHEMA", "/events/schema.yaml"))
        _schema_cache = yaml.safe_load(path.read_text())
    return _schema_cache


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _is_timestamp(value: object) -> bool:
    try:
        datetime.fromisoformat(str(value))
    except ValueError:
        return False
    return isinstance(value, str)


def _is_uuid(value: object) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return isinstance(value, str)


_TYPE_CHECKS = {
    "int": lambda v, spec: isinstance(v, int) and not isinstance(v, bool),
    "string": lambda v, spec: isinstance(v, str),
    "map": lambda v, spec: isinstance(v, dict),
    "uuid": lambda v, spec: _is_uuid(v),
    "timestamp": lambda v, spec: _is_timestamp(v),
    "enum": lambda v, spec: v in spec.get("values", []),
}


def _validate_field(owner: str, key: str, value: object, spec: dict) -> None:
    check = _TYPE_CHECKS.get(spec.get("type"))
    if check is not None and not check(value, spec):
        raise ValueError(f"'{key}' of '{owner}' is not a valid {spec['type']}")
    if isinstance(value, str) and _EMAIL.search(value):
        raise ValueError(f"'{key}' of '{owner}' looks like an email address")


def _validate_envelope(schema: dict, envelope: dict) -> None:
    for field, spec in schema["envelope"].items():
        if spec.get("set_by"):
            continue
        value = envelope.get(field)
        if value in (None, ""):
            if spec.get("required"):
                raise ValueError(f"envelope field '{field}' is required")
            continue
        _validate_field("envelope", field, value, spec)


def _validate_properties(name: str, schema: dict, properties: dict) -> None:
    declared = schema["events"][name].get("properties", {})
    forbidden = set(schema["naming"]["forbidden_in_properties"])
    for key in properties:
        if key in forbidden or key not in declared:
            raise ValueError(f"property '{key}' is not declared for event '{name}'")
    for key, spec in declared.items():
        if key not in properties:
            if spec.get("required", True):
                raise ValueError(f"property '{key}' is required for event '{name}'")
            continue
        _validate_field(name, key, properties[key], spec)


def emit_event(
    name: str,
    *,
    user_pseudo_id: str,
    session_id: str,
    platform: str,
    app_version: str,
    trace_id: str | None = None,
    **properties,
) -> None:
    """Emit a product event, refusing anything that does not follow events/schema.yaml: undeclared events or
    properties, missing required fields, wrong types or enum values, and values that look like an email."""
    schema = _schema()
    spec = schema["events"].get(name)
    if spec is None:
        raise ValueError(f"event '{name}' is not declared in schema.yaml")

    event = {
        "event_id": str(uuid.uuid4()),
        "event_name": name,
        "schema_version": schema["schema_version"],
        "client_ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "user_pseudo_id": user_pseudo_id,
        "session_id": session_id,
        "platform": platform,
        "app_version": app_version,
        "trace_id": trace_id,
        "properties": properties,
    }
    _validate_envelope(schema, event)
    _validate_properties(name, schema, properties)
    logging.getLogger("product_events").info("product_event", extra={"fields": {"event": event}})
