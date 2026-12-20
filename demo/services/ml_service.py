"""Ranking service: reads the user's features from the feature store and returns recommended products."""
import hashlib
import os
import random
import time

import redis
from fastapi import FastAPI
from opentelemetry import metrics, propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.trace import Link
from pydantic import BaseModel

from common import telemetry
from common.catalog import POPULAR_FALLBACK, PRODUCTS, category_of, products_in

STALE_AFTER_S = 15
MODEL_VERSIONS = {"normal": "2026.12-a", "slow": "2026.12-b"}

tracer = telemetry.setup("ml-service", team="ml-platform")
store = redis.Redis(host=os.getenv("REDIS_HOST", "redis"), decode_responses=True)
age_histogram = metrics.get_meter("ml-service").create_histogram(
    "reco.feature.age", unit="s", description="Age of user features when the ranking model reads them"
)

app = FastAPI()
FastAPIInstrumentor.instrument_app(app)


class RankIn(BaseModel):
    user: str
    k: int = 3


def _pipeline_source(user: str) -> tuple[list[Link], str | None]:
    """Where did these features come from? Returns a span link to the pipeline span that wrote them and
    the OpenLineage run id. The link can dangle (tail sampling may drop that trace); the run id never does,
    because lineage events are logs, not sampled traces."""
    traceparent, run_id = store.hmget(f"features:{user}", "source_traceparent", "run_id")
    if not traceparent:
        return [], None
    producer = trace.get_current_span(propagate.extract({"traceparent": traceparent}))
    return [Link(producer.get_span_context())], run_id


def _score(user: str, product_id: str) -> float:
    digest = int(hashlib.sha256(f"{user}:{product_id}".encode()).hexdigest(), 16)
    return round(0.6 + (digest % 40) / 100, 2)


@app.post("/rank")
def rank(body: RankIn) -> dict:
    model_slow = store.get("fault:ml") == "slow"
    version = MODEL_VERSIONS["slow" if model_slow else "normal"]

    links, run_id = _pipeline_source(body.user)
    lookup_attrs = {"db.system": "redis", "db.operation": "HGETALL"}
    with tracer.start_as_current_span("features.lookup", links=links, attributes=lookup_attrs) as span:
        features = store.hgetall(f"features:{body.user}")
        span.set_attribute("features.found", bool(features))
        if run_id:
            span.set_attribute("features.source_run_id", run_id)
        age = time.time() - float(features["updated_at"]) if features else None
        span.set_attribute("features.stale", age is not None and age > STALE_AFTER_S)
        if age is not None:
            span.set_attribute("features.age_s", round(age, 1))
            age_histogram.record(age)

    personalization = "personalized" if features else "fallback"
    rank_attrs = {
        "model.name": "product-ranker",
        "model.version": version,
        "candidates": len(PRODUCTS),
        "personalization": personalization,
    }
    with tracer.start_as_current_span("ml.rank", attributes=rank_attrs):
        time.sleep(random.uniform(2.5, 3.5) if model_slow else random.uniform(0.03, 0.08))
        if features:
            ranked = sorted(products_in(features["top_category"]), key=lambda p: -_score(body.user, p))
        else:
            ranked = POPULAR_FALLBACK
        items = [
            {"product_id": p, "category": category_of(p), "score": _score(body.user, p)}
            for p in ranked[: body.k]
        ]

    return {
        "items": items,
        "model_version": version,
        "personalization": personalization,
        "features_age_s": round(age, 1) if age is not None else None,
    }
