"""Backend API: serves recommendations through the ranking service and accepts orders into the queue."""
import json
import logging
import os
import time
import uuid

import redis
import requests
from fastapi import FastAPI, Header, HTTPException
from opentelemetry import baggage, propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.trace import SpanKind
from pydantic import BaseModel

from common import telemetry

QUEUE = "order_events"
ML_URL = os.getenv("ML_URL", "http://ml-service:8000/rank")

tracer = telemetry.setup("backend-api", team="commerce-backend")
RequestsInstrumentor().instrument()
log = logging.getLogger("backend")
store = redis.Redis(host=os.getenv("REDIS_HOST", "redis"), decode_responses=True)

app = FastAPI()
FastAPIInstrumentor.instrument_app(app)


class OrderItem(BaseModel):
    product_id: str
    category: str
    recommended: bool


class OrderIn(BaseModel):
    items: list[OrderItem]
    contact_email: str
    delivery_note: str | None = None


def _tag_cohort() -> None:
    cohort = baggage.get_baggage("experiment.cohort") or "none"
    trace.get_current_span().set_attribute("experiment.cohort", cohort)


@app.get("/recommendations")
def recommendations(x_user_pseudo_id: str = Header(...)) -> dict:
    _tag_cohort()
    try:
        response = requests.post(ML_URL, json={"user": x_user_pseudo_id, "k": 3}, timeout=8)
        response.raise_for_status()
    except requests.RequestException as exc:
        log.error("ranking service failed", extra={"fields": {"error": str(exc)}})
        raise HTTPException(status_code=502, detail="recommendations unavailable") from exc
    return response.json()


@app.post("/orders", status_code=201)
def create_order(body: OrderIn, x_user_pseudo_id: str = Header(...)) -> dict:
    _tag_cohort()
    order_id = uuid.uuid4().hex
    recommended = sum(1 for item in body.items if item.recommended)
    span = trace.get_current_span()
    span.set_attribute("order.items_count", len(body.items))
    span.set_attribute("order.recommended_items_count", recommended)

    # Deliberate mistake: simulates a team putting personal data and free text into telemetry.
    # The Collector is only a safety net: it deletes the denied key and masks email addresses, and it would
    # not recognize a phone or an address in the note (see collector/config.yaml).
    span.set_attribute("user.email", body.contact_email)
    if body.delivery_note:
        span.set_attribute("order.delivery_note", body.delivery_note)

    with tracer.start_as_current_span("order.enqueue", kind=SpanKind.PRODUCER) as enqueue:
        headers: dict = {}
        propagate.inject(headers)
        enqueue.set_attribute("queue.name", QUEUE)
        enqueue.set_attribute("queue.depth_at_enqueue", store.llen(QUEUE))
        event = {
            "order_id": order_id,
            "user": x_user_pseudo_id,
            "items": [item.model_dump() for item in body.items],
            "occurred_at": time.time(),
            "headers": headers,
        }
        store.lpush(QUEUE, json.dumps(event))

    log.info("order accepted", extra={"fields": {"order_id": order_id, "items": len(body.items)}})
    return {"order_id": order_id}
