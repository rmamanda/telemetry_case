# Telemetry & Observability case: a purchase journey with recommendations

Architecture and reference implementation for measuring one customer journey across a **mobile app, backend services, data
pipelines and an ML service**, finding and fixing failures in it, and measuring the product on top of it.

- [Architecture](#architecture)
- [Run it](#run-it)
- [Failure scenarios](#failure-scenarios)
- [What is real and what is simulated](#what-is-real-and-what-is-simulated)
- [Known limitations](#known-limitations)
- [Repository map](#repository-map)

## Architecture

![Architecture overview](docs/images/01-architecture-overview.png)

The slide above is the whole picture: tools, flows and what is built. The next one shows how the collected events become indicators and
actions. The documents in `docs/` hold the details.

![From events to indicators to action](docs/images/02-events-to-action.png)

The same journey as a diagram:

```mermaid
flowchart LR
    M[Mobile app] -- "GET /recommendations" --> B[Backend API]
    B -- "rank(user)" --> L[ML ranking service]
    L -- "read features" --> F[(Feature store)]
    M -- "POST /orders" --> B
    B -- "order event" --> Q[[Queue]]
    Q --> P[Data pipelines]
    P -- "update features" --> F
    P -. "extension, not built" .-> R[(Reporting tables and reports)]
    P -. "lineage events" .-> O[(Lineage)]
```

The read path (app, API, model, feature store) must be fast. The write path (order, queue, pipeline, feature store) must be fresh.
They meet in the feature store: if the pipeline stops, the model keeps answering quickly with outdated data and recommendations get
worse without a single error. The same pipelines could also feed customer and operations reports, an extension that is not built.

Observability around it:

1. **One request, one ID.** The app starts a trace and the same `trace_id` follows the request through HTTP and inside the queue
   message to the pipeline (in the POC each pipeline run handles one message; a batch run would get its own trace and link back to
   each message with span links). The model records the age of the features it read and the `run_id` of the pipeline run that wrote them.
2. **One control point.** Services send OpenTelemetry data to a Collector, which removes personal data, samples traces and derives
   metrics. Metrics and alerts go to Prometheus, traces to Tempo, and Grafana reads both.
3. **Alerts have owners.** Every alert carries a severity, one owning team, a scope and a runbook.
4. **Measure the data, not only the service.** The SLIs include the age of the data and the acceptance of recommendations, next to
   latency and errors.

| The test asks | Where it is answered |
|---|---|
| Measure a request across mobile, backend, pipeline and ML | [01 · Platform architecture](docs/01-platform-design.md), sections 3.1 and 3.5, and the demo |
| Show how an engineer finds and fixes a failure | [02 · Incident playbook](docs/02-incident-playbook.md), reproducible with `make break-pipeline` |
| Events and metrics for activation, engagement, retention, adoption | [03 · Metrics, data quality and governance](docs/03-metrics-and-governance.md) and [`events/schema.yaml`](events/schema.yaml) |
| Privacy, cost, consistency, evaluating a product change | [03 · Metrics, data quality and governance](docs/03-metrics-and-governance.md), enforced in [`collector/config.yaml`](demo/collector/config.yaml) |

## Run it

Requires Docker with Compose. The first run builds the demo image.

```bash
make up
```

Give it about a minute, because the simulated app has to generate traffic first.

| What | Where |
|---|---|
| Dashboard "Purchase journey: health" | `http://localhost:3000` |
| Traces | Grafana, Explore, data source **Tempo** (TraceQL). The API and the MCP server are on `http://localhost:3200` |
| Alerts | `http://localhost:9090/alerts` |

Example TraceQL queries for Explore:

```
{ resource.service.name = "ml-service" && name = "features.lookup" && span.features.stale = true }
{ name = "ml.rank" && span.model.version = "2026.12-b" }
```

All the logs of one trace, joined by its ID:

```bash
make logs-trace TRACE=<trace_id>
```

Stop and remove everything with `make down`.

## Failure scenarios

Two failures are injected with one command each, and both are removed with `make heal`.

| | Silent failure | Loud failure |
|---|---|---|
| Command | `make break-pipeline` | `make break-model` |
| What breaks | The pipeline stops refreshing user features | A new ranking model version (`2026.12-b`) is slow |
| Errors | None | None, only slow |
| Alerts that fire (within about 2 min, shown as Pending first) | `FeatureFreshnessSLOBreach`, `PipelineBacklog`, `RecommendationAcceptanceDrop` | `RecommendationLatencySLOBreach` |
| Caught by a classic latency or error alert | **No** | Yes |
| Walkthrough | [02 · section 3](docs/02-incident-playbook.md#3-silent-failure) | [02 · section 4](docs/02-incident-playbook.md#4-loud-failure) |

Measured on a local run:

| | Healthy | Silent failure | Loud failure |
|---|---|---|---|
| Recommendation acceptance | 72 % | **31 %** | 48 % |
| Feature age p95 | 2 s | **99 s** | 2 s |
| Latency p95 | ~100 ms | ~96 ms | **4.8 s** |
| Errors | 0 | **0** | 0 |

Typical session:

```bash
make break-pipeline     # watch the dashboard, and the alerts page: rules show Pending, then Firing, within about 2 minutes
make heal               # acceptance and feature age recover in about 90 seconds
make break-model
make heal
```

The pipeline also has delivery rules: a failing event is retried three times and then goes to a dead-letter queue
(`PipelineDeadLetters`), a repeated order is ignored, and events left in flight by a crash are recovered on restart. These rules are implemented in the worker, and no `make` target
injects those failures, so they are not demonstrated in the run.

## What is real and what is simulated

Real: OpenTelemetry instrumentation and context propagation (HTTP and queue messages), the Collector (personal data removal, tail
sampling, span-derived metrics), alerts with owners and severity, the dashboard, schema validation of product events, and the
pipeline's delivery behavior.

Simulated: the mobile app is a Python process that generates traffic and user behavior, the feature store is Redis, lineage events
are OpenLineage-shaped log lines, and the acceptance counter comes from the simulator (in production it would come from the
warehouse).

## Known limitations

- **Described, not built:** the reporting side and the data path to the lakehouse (selected events, not copies of traces or logs), execution events as a table, data quality gates
  (quarantine, expectations, reconciliation), retention tiers and cost attribution, paging and incident tooling.
- **Partly covered:** `order_placed` is emitted by the simulated app only, with no server-side emission and no daily client-to-backend
  comparison yet (so client and backend consistency is not implemented), `feature_exposed` is in the schema but nothing emits it,
  and the backend does not set `service.version` yet.
- **No automated tests or CI.** Verification is manual through the commands above. The alert and schema checks that the docs place
  in CI are a design.
- **Sampling trade-off:** tail sampling drops most healthy traces, so a link to an old trace can dangle and not every affected
  recommendation has a trace. Metrics detect the degradation, kept traces help locate the cause, and lineage is not sampled.
- **No raw user ID reaches telemetry,** so per-user debugging goes through the order ID.
- **The Tempo MCP server is a preview feature** upstream and may change.
- **Out of scope:** offline buffering and other mobile-specific collection.
- Numbers in the docs come from a local run. Production baselines differ.

## Repository map

```
docs/                    architecture, incident playbook, metrics and governance, read in order
docs/images/             two overview slides (PNG)
events/schema.yaml       event contract and metric definitions
demo/services/           mobile simulator, backend API, pipeline worker, ML ranking service
demo/common/             the shared telemetry library every service uses
demo/collector/          personal data removal, tail sampling, span-derived metrics
demo/tempo/              trace storage, with its MCP server enabled
demo/prometheus/         SLO alerts with owner and runbook
demo/grafana/            provisioned dashboard and data sources
Makefile                 up, down, fault injection, heal, logs-trace
```
