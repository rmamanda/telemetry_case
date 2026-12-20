"""Data pipeline worker: consumes order events and keeps each user's features fresh for the ranking model.

Delivery guarantees (at-least-once, made safe by idempotency):
- an event being processed sits in a "processing" list, so a crash does not lose it;
- a failed event is retried, then moved to a dead-letter queue instead of being dropped;
- an order already processed is ignored, so a retry or a replay never counts twice (the effects and the
  "processed" marker are written in one transaction, so a crash cannot leave one without the other).
"""
import json
import logging
import os
import time
import uuid
from collections import Counter
from datetime import datetime, timezone

import redis
from opentelemetry import metrics, propagate, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import SpanKind

from common import telemetry

QUEUE = "order_events"
PROCESSING = "order_events:processing"
DLQ = "order_events:dlq"
MAX_ATTEMPTS = 3
HISTORY_SIZE = 3
DEDUP_TTL_S = 24 * 3600
DATASET_VERSION = "orders-2026-12-17"
PRODUCER = "https://example.com/telemetry-case/pipeline-worker"
JOB = {"namespace": "purchase-platform", "name": "user_feature_refresh"}

tracer = telemetry.setup("pipeline-worker", team="data-engineering")
log = logging.getLogger("worker")
store = redis.Redis(host=os.getenv("REDIS_HOST", "redis"), decode_responses=True)

meter = metrics.get_meter("pipeline-worker")
lag_histogram = meter.create_histogram(
    "pipeline.feature.lag", unit="s", description="Time from order placed to user features updated"
)
duplicates = meter.create_counter("pipeline.events.duplicates", description="Events ignored because already processed")


def _depth(queue: str):
    def callback(_: CallbackOptions):
        yield Observation(store.llen(queue))

    return callback


meter.create_observable_gauge("pipeline.queue.depth", callbacks=[_depth(QUEUE)], description="Order events waiting")
meter.create_observable_gauge("pipeline.dlq.depth", callbacks=[_depth(DLQ)], description="Events given up on")


def _emit_lineage(event_type: str, run_id: str, order_id: str | None = None, error: str | None = None) -> None:
    """OpenLineage-shaped run event. Written to the log stream in this demo; in production it goes to the
    lineage backend. The custom facet ties the dataset run to the trace."""
    facets: dict = {}
    span_ctx = trace.get_current_span().get_span_context()
    if span_ctx.is_valid:
        facets["telemetry_trace"] = {
            "_producer": PRODUCER,
            "_schemaURL": "https://example.com/telemetry-case/facets/telemetry_trace.json",
            "trace_id": format(span_ctx.trace_id, "032x"),
            "order_id": order_id,
        }
    if error:
        facets["errorMessage"] = {
            "_producer": PRODUCER,
            "_schemaURL": "https://openlineage.io/spec/facets/1-0-0/ErrorMessageRunFacet.json",
            "message": error,
            "programmingLanguage": "python",
        }
    event = {
        "eventType": event_type,
        "eventTime": datetime.now(timezone.utc).isoformat(),
        "producer": PRODUCER,
        "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
        "run": {"runId": run_id, "facets": facets},
        "job": JOB,
        "inputs": [{"namespace": "redis", "name": f"queue.{QUEUE}"}],
        "outputs": [{"namespace": "redis", "name": "features.user"}],
    }
    logging.getLogger("openlineage").info("openlineage_event", extra={"fields": {"openlineage": event}})


def _update_features(user: str, items: list[dict], run_id: str, order_id: str) -> None:
    """Writes the history, the features and the "processed" marker in one Redis transaction, so a crash
    leaves either all of it or none of it, and a retry never counts the same order twice."""
    dominant = Counter(item["category"] for item in items).most_common(1)[0][0]
    recent = store.lrange(f"history:{user}", 0, HISTORY_SIZE - 2)
    top_category = Counter([dominant, *recent]).most_common(1)[0][0]

    carrier: dict = {}
    propagate.inject(carrier)
    with store.pipeline(transaction=True) as tx:
        tx.lpush(f"history:{user}", dominant)
        tx.ltrim(f"history:{user}", 0, HISTORY_SIZE - 1)
        tx.hset(
            f"features:{user}",
            mapping={
                "top_category": top_category,
                "updated_at": time.time(),
                "source_traceparent": carrier["traceparent"],
                "run_id": run_id,
            },
        )
        tx.set(f"processed:{order_id}", 1, ex=DEDUP_TTL_S)
        tx.execute()


def _process(message: dict) -> None:
    order_id = message["order_id"]
    if store.exists(f"processed:{order_id}"):
        duplicates.add(1)
        log.info("duplicate event ignored", extra={"fields": {"order_id": order_id}})
        return

    context = propagate.extract(message["headers"])
    wait_ms = round((time.time() - message["occurred_at"]) * 1000)
    attributes = {"queue.name": QUEUE, "queue.wait_ms": wait_ms, "delivery.attempt": message.get("attempts", 0) + 1}

    with tracer.start_as_current_span(
        "order_event.consume", context=context, kind=SpanKind.CONSUMER, attributes=attributes
    ):
        run_id = str(uuid.uuid4())
        _emit_lineage("START", run_id, order_id)
        try:
            update_attrs = {"batch.size": 1, "dataset.version": DATASET_VERSION, "openlineage.run_id": run_id}
            with tracer.start_as_current_span("pipeline.update_features", attributes=update_attrs):
                _update_features(message["user"], message["items"], run_id, order_id)
        except Exception as exc:
            _emit_lineage("FAIL", run_id, order_id, error=str(exc))
            raise
        lag_histogram.record(time.time() - message["occurred_at"])
        _emit_lineage("COMPLETE", run_id, order_id)


def _handle(raw: str) -> None:
    try:
        message = json.loads(raw)
        _process(message)
    except Exception as exc:
        _retry_or_dead_letter(raw, exc)


def _retry_or_dead_letter(raw: str, exc: Exception) -> None:
    try:
        message = json.loads(raw)
    except ValueError:
        store.lpush(DLQ, raw)
        log.error("malformed event dead-lettered", extra={"fields": {"error": str(exc)}})
        return

    attempts = message.get("attempts", 0) + 1
    message.update({"attempts": attempts, "last_error": str(exc)})
    target = DLQ if attempts >= MAX_ATTEMPTS else QUEUE
    store.lpush(target, json.dumps(message))
    log.error(
        "event failed",
        extra={"fields": {"order_id": message.get("order_id"), "attempt": attempts, "moved_to": target, "error": str(exc)}},
    )


def _recover_in_flight() -> None:
    """After a crash, events left in the processing list go back to the queue. Idempotency makes this safe."""
    recovered = 0
    while store.lmove(PROCESSING, QUEUE, "RIGHT", "LEFT") is not None:
        recovered += 1
    if recovered:
        log.warning("recovered in-flight events", extra={"fields": {"count": recovered}})


def _stalled() -> bool:
    return store.get("fault:pipeline") == "stalled"


def main() -> None:
    log.info("worker started")
    _recover_in_flight()
    while True:
        if _stalled():
            reason = "upstream partition has not landed (simulated)"
            log.warning("consumer paused", extra={"fields": {"reason": reason, "queue_depth": store.llen(QUEUE)}})
            _emit_lineage("FAIL", str(uuid.uuid4()), error=reason)
            time.sleep(5)
            continue
        raw = store.blmove(QUEUE, PROCESSING, 2, "RIGHT", "LEFT")
        if raw is None:
            continue
        _handle(raw)
        store.lrem(PROCESSING, 1, raw)


if __name__ == "__main__":
    main()
