"""Simulates the mobile app: starts the traces on the "device" and behaves like users with changing tastes."""
import logging
import os
import random
import threading
import time
import uuid

import requests
from opentelemetry import baggage, context, metrics
from opentelemetry.instrumentation.requests import RequestsInstrumentor

from common import telemetry
from common.catalog import CATEGORIES, category_of, products_in

BACKEND = os.getenv("BACKEND_URL", "http://backend:8000")
CONCURRENCY = int(os.getenv("SIM_CONCURRENCY", "4"))
TASTE_DRIFT_S = int(os.getenv("TASTE_DRIFT_S", "20"))
APP_VERSIONS = ["3.14.0", "3.15.0"]

tracer = telemetry.setup("mobile-app-sim", team="mobile")
RequestsInstrumentor().instrument()
log = logging.getLogger("mobile")

meter = metrics.get_meter("mobile-app-sim")
items_shown = meter.create_counter("product.reco.items_shown", description="Recommended items shown")
items_added = meter.create_counter("product.reco.items_added", description="Recommended items added to cart")


def _favorite_category(user_index: int) -> str:
    """Ground truth of what the user wants right now. It changes over time (taste drift)."""
    epoch = int((time.time() + user_index * 7) / TASTE_DRIFT_S)
    return CATEGORIES[(epoch + user_index) % len(CATEGORIES)]


def _view_recommendations(identity: dict, headers: dict) -> list[dict]:
    started = time.time()
    attrs = {"app.version": identity["app_version"], "os.name": identity["platform"], "network.type": "wifi"}
    with tracer.start_as_current_span("user.action.view_recommendations", attributes=attrs) as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        response = requests.get(f"{BACKEND}/recommendations", headers=headers, timeout=12)
        response.raise_for_status()
        data = response.json()
        telemetry.emit_event(
            "recommendations_viewed",
            trace_id=trace_id,
            items_shown=len(data["items"]),
            latency_ms=round((time.time() - started) * 1000),
            model_version=data["model_version"],
            personalization=data["personalization"],
            **identity,
        )
    return data["items"]


def _place_order(identity: dict, headers: dict, items: list[dict], user_index: int) -> None:
    attrs = {"app.version": identity["app_version"], "os.name": identity["platform"], "network.type": "wifi"}
    with tracer.start_as_current_span("user.action.place_order", attributes=attrs) as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        payload = {
            "items": items,
            "contact_email": f"user{user_index}@example.com",
            "delivery_note": f"call user{user_index}@example.com on arrival" if random.random() < 0.2 else None,
        }
        response = requests.post(f"{BACKEND}/orders", json=payload, headers=headers, timeout=8)
        response.raise_for_status()
        recommended = sum(1 for item in items if item["recommended"])
        telemetry.emit_event(
            "order_placed",
            trace_id=trace_id,
            items_count=len(items),
            recommended_items_count=recommended,
            order_value_bucket="small" if len(items) < 3 else "medium",
            **identity,
        )


def _shopping_cycle(user_index: int, session_id: str) -> None:
    pseudo_id = telemetry.pseudonymize(f"user-{user_index}")
    cohort = "variant_b" if int(pseudo_id, 16) % 2 else "control"
    identity = {
        "user_pseudo_id": pseudo_id,
        "session_id": session_id,
        "platform": "ios" if user_index % 2 else "android",
        "app_version": random.choice(APP_VERSIONS),
    }
    headers = {"x-user-pseudo-id": pseudo_id}
    favorite = _favorite_category(user_index)

    token = context.attach(baggage.set_baggage("experiment.cohort", cohort))
    try:
        recommended = _view_recommendations(identity, headers)
        metric_attrs = {"experiment.cohort": cohort, "platform": identity["platform"]}
        items_shown.add(len(recommended), metric_attrs)

        cart = []
        for position, item in enumerate(recommended):
            chance = 0.85 if item["category"] == favorite else 0.05
            if random.random() < chance:
                cart.append({"product_id": item["product_id"], "category": item["category"], "recommended": True})
                items_added.add(1, metric_attrs)
                telemetry.emit_event("recommended_item_added", position=position, **identity)

        chosen = {item["product_id"] for item in cart}
        organic = [p for p in products_in(favorite) if p not in chosen]
        for product_id in random.sample(organic, k=min(len(organic), random.randint(1, 2))):
            cart.append({"product_id": product_id, "category": category_of(product_id), "recommended": False})
        _place_order(identity, headers, cart, user_index)
    except requests.RequestException as exc:
        log.error("user action failed", extra={"fields": {"error": str(exc)}})
    finally:
        context.detach(token)


def _run_user(user_index: int) -> None:
    session_id = uuid.uuid4().hex
    while True:
        try:
            _shopping_cycle(user_index, session_id)
        except Exception:
            log.exception("simulated user cycle failed", extra={"fields": {"user_index": user_index}})
        time.sleep(random.uniform(1.0, 2.0))


def main() -> None:
    log.info("simulator started", extra={"fields": {"concurrency": CONCURRENCY}})
    time.sleep(8)  # let the stack come up
    for index in range(CONCURRENCY):
        threading.Thread(target=_run_user, args=(index + 1,), daemon=True).start()
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
