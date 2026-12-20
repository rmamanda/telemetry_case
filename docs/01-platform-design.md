# 01 · Platform architecture: telemetry and observability

Architecture for telemetry across the data platform, using one purchase journey as the reference implementation.

## 1. Platform overview

The reference platform is a purchase experience with personalized recommendations, served to mobile and web apps and powered by data
pipelines and an ML ranking model. The same pipelines could also feed customer and operations reports, an extension that the
reference implementation does not build.

The quality of recommendations depends on fresh, reliable data. When feature pipelines stop updating, the model can remain available
and respond normally, while serving recommendations based on stale data. Customer experience and business outcomes can degrade
without triggering a single technical error. This architecture connects pipeline health to model behavior and customer outcomes,
making these silent failures visible.

```mermaid
flowchart LR
    M[Mobile / Web] -- "GET /recommendations" --> B[Backend API]
    B -- "rank(user)" --> L[ML ranking service]
    L -- "read features" --> F[(Feature store)]
    M -- "POST /orders" --> B
    B -- "order event" --> Q[[Queue]]
    Q --> P[Data pipelines]
    P -- "update features" --> F
    P -. "extension, not built" .-> R[(Reporting tables)]
    P -. "lineage events" .-> O[(Lineage)]
```

| Component | Role | In the POC | In production |
|---|---|---|---|
| Mobile / web | The experience. Starts the trace, emits product events | Python simulator | Native and web apps with the OpenTelemetry SDK |
| Backend API | Entry point. Serves recommendations, accepts orders | FastAPI service | Same |
| ML ranking service | Ranks products for a user from their features | FastAPI service | Managed model serving |
| Feature store | Per-user features the model reads | Redis | Feature store with an online store |
| Queue | Decouples an order from the work it triggers | Redis list | A managed stream |
| Data pipelines | Turn order events into fresh features and curated reporting tables | Python worker (features only) | Scheduled or streaming jobs |
| Reporting tables and reports (extension) | Serve customer and operations reports | Described, not built | Curated lakehouse tables and BI dashboards |
| Lineage | Records which run produced which data | OpenLineage-shaped events in logs | OpenLineage events and the catalog's lineage |

The read path (app, API, model, feature store) must be fast, and the write path (order, queue, pipeline, feature store) must be
fresh. They meet in the feature store, which makes the pipeline the part of the platform that users feel indirectly, and the one that
needs its own signals.

The pipeline refreshes features continuously, and the model is retrained and released on its own schedule. The two cycles fail
differently, so the first question about a degraded recommendation is which one is involved.

| Cycle | What happens | Cadence | Signals when it breaks |
|---|---|---|---|
| **Feature refresh** | Orders become fresh per-user features that the model reads at inference | Minutes | Feature age, backlog, dead letters, `features.stale` |
| **Model retraining and release** | Historical data trains a new model version, which is then released | Days to weeks | `model.version`, offline evaluation, latency and acceptance by version |

Stale features with an unchanged `model.version` point to the refresh. A change right after a release points to the model. The POC
runs the refresh cycle only: the model is fixed, and a release is simulated by switching `model.version` (the loud failure in
[02](02-incident-playbook.md#4-loud-failure)).

Services send OpenTelemetry data to a Collector, which removes personal data, samples and derives metrics. Metrics and alerts go to
Prometheus, traces to Tempo, and Grafana reads both.

## 2. Problem

Application tools do not see data pipelines. One that silently stops raises no error, and the symptom shows up later as worse
recommendations or a stale report. System and product signals share no ID, so "acceptance dropped" cannot be tied to "this pipeline
run". Signals have no single owner, alerts carry no consistent severity, and the history of runs and releases cannot be analyzed.

## 3. Architecture

### 3.1 One telemetry contract

Every layer emits signals under the same contract, so they can be joined and routed. Each field applies where it makes sense (for
example, `run_id` and `dataset` only on pipelines), and the reference implementation populates a subset (see
[03](03-metrics-and-governance.md#8-what-is-implemented)).

| Field | Why |
|---|---|
| `system` (service or pipeline name) | What produced the signal |
| `team` (owner) | Who is responsible, and who gets paged |
| `trace_id` | Joins one user action across every layer |
| `run_id` and `dataset` (pipelines) | Joins a data run to its lineage event and to the features it produced |
| `version` (build, model, dataset) | Tells a bad release from a bad day |

Context travels in message headers, not in payloads. The instrumentation contract allows only allowlisted attributes and no personal data. The Collector removes forbidden data as an
additional safeguard. In the reference implementation, product events are validated at emission and span attributes are not yet
validated (see [03](03-metrics-and-governance.md#52-privacy)). Logs are
structured JSON with `trace_id` and `span_id`, so a log line joins its trace.

The reference implementation uses a shared Python library that validates product events against the schema at emission, with
personal data checks in the OpenTelemetry Collector. OpenTelemetry keeps instrumentation independent of the observability backend,
making it easier to evolve the stack without changing application instrumentation.

### 3.2 Execution events as data

Execution events are modeled as data, so their history can be joined and analyzed. An execution event carries system, team,
`run_id`, `trace_id`, kind (pipeline run, deploy, model release), status, start and end, version and error. This answers what a
dashboard cannot: which run or release preceded a degradation, and how long runs and releases take per team. These records are part
of what the data path carries to the lakehouse (section 3.3).

### 3.3 Hot path and data path

Two paths with different jobs. The lakehouse is an extension of the data platform for historical analysis, and it is not part of
the observability pipeline.

```mermaid
flowchart LR
    S[Services and apps] -- "OTLP" --> C[Collector]
    C --> H["Hot path: Prometheus, Tempo, Grafana, alerts"]
    E["Product events, execution events, quality results"] -. "proposed" .-> L[(Lakehouse)]
    L -.-> A["Historical analysis: reliability and business impact"]
```

**Hot path (implemented).** The Collector sends metrics to Prometheus and traces to Tempo, and Grafana reads both. This path serves
detection, alerts and troubleshooting in minutes, and it is the only alerting source.

**Data path (proposed extension).** A selected set of records goes to the lakehouse:

- product events, such as `order_placed` and `recommendations_viewed`;
- pipeline execution and lineage events (START, COMPLETE, FAIL);
- data quality results;
- whatever else a historical reliability or business-impact analysis needs.

Traces, logs and metrics are not copied wholesale. They stay on the hot path and expire there. How these records leave their
producers and reach the lakehouse is a production decision and is not designed here. Once ingested, they are organized in bronze,
silver and gold. The `trace_id`, `order_id` and `run_id` they carry still point back to a trace while it is retained.

The value is analysis that connects the layers: which periods of low feature freshness preceded a drop in acceptance, how long the
recovery took, how many orders were affected, and which pipeline run or release came before. In the reference implementation the
product events and lineage events are structured log lines, and nothing lands in a lakehouse. Only the hot path is built.

**Sampling.** Diagnostic telemetry is sampled and business data is not. Metrics detect a degradation, and the traces that are kept
help locate its cause. Not every affected recommendation has a trace available, because healthy-looking traces are kept only by the
baseline. Tail sampling at the Collector keeps every trace with an
error or a duration above the SLO, and product and lineage events are never sampled. The POC keeps every error, every trace above 2 s
and a 25 % baseline. The order inside the Collector matters: an ingest pipeline (memory limit, personal data removal) feeds the
span-metrics connector, so metrics are derived **before** sampling and reflect all traffic that reaches the Collector, and it also forwards the spans to a second
pipeline that applies tail sampling and exports to Tempo ([`config.yaml`](../demo/collector/config.yaml)). Metric labels are an
allowlist of low-cardinality dimensions (the POC uses model version, experiment cohort and a stale flag), and `trace_id`, `order_id`
and `user_pseudo_id` are never labels. Tail sampling needs every span of a trace to reach the same Collector instance, which a
multi-instance production setup has to guarantee (for example, by routing on trace ID). The POC runs one instance.

### 3.4 Pipeline reliability

A pipeline owes the platform four things: at-least-once delivery (retries with a defined policy, then a dead-letter queue, and
recovery of messages left in flight), safe repetition (idempotent processing, so a redelivery is not counted twice), its own lag,
depth and lineage, and an owner and a freshness target. No pipeline can promise to never lose an event, so the goal is that a stuck or
failed event is visible through the backlog and dead-letter alerts. The POC worker implements these behaviors in miniature.

### 3.5 Following a request across layers

| ID | Created by | Joins |
|---|---|---|
| `trace_id` | The mobile app, when the user acts | Every span, log and product event of one action |
| `order_id` | Backend | The order, the pipeline run and the support ticket |
| `run_id` | The pipeline (OpenLineage) | A feature update and the lineage event that describes it |
| `user_pseudo_id` | Identity service | Product analytics only. **Never** on spans or metrics |

The app starts the trace (W3C `traceparent`), and between the backend and the pipeline the context travels in the message headers.
The pipeline and the model never call each other, so the pipeline saves its `run_id` next to the features it writes, and the model
records it (`features.source_run_id`) and the features' age when it reads them. A bad recommendation leads straight to the pipeline
run that produced its data.

In the POC each run handles one message, so the trace continues into the pipeline. A batch run processes many messages and cannot
belong to one user's trace: it gets its own trace and `run_id`, each message keeps its origin context as a span link, and orders are
related to the run through `order_id` and lineage.

### 3.6 Ownership

| Scope | Owner | Owns |
|---|---|---|
| Mobile and web apps | Mobile / web team | Client-side SLIs, app instrumentation |
| API and orders | Commerce backend | API and order SLIs |
| Data pipelines, feature freshness and reporting tables | Data engineering | Freshness SLI, backlog, dead letters, lineage, freshness and correctness of reporting tables (report owners own the content) |
| Ranking model and serving | ML platform | Model latency and version, feature age at read time |
| Product outcomes | Product analytics | Event schema, acceptance and the other product metrics |
| Telemetry standards and shared infrastructure | Data Platform | The contract, shared libraries, Collector, alert templates, telemetry tables and cost |

Data Platform provides the standards and the shared telemetry infrastructure, connecting pipelines, features, ML and business results.
Domain teams own their SLIs, alerts and runbooks, and Data Platform never owns other teams' alerts. For an alert that spans scopes,
the alert owner is the first responder who triages, and the fix owner is the scope the triage points to.

## 4. Success measures

- Share of incidents detected by an alert instead of a user.
- Time from alert to a named cause, without the author present.
- Share of critical journeys with a trace and a freshness SLI.
- Personal-data fields found in stored telemetry by a daily scan: zero.
- Telemetry cost per million requests, with an owner and a budget per service.

Targets are set with each owning team once their baselines are known.

## 5. Risks and trade-offs

- **A lakehouse is not real time,** so alerting stays on the hot path.
- **Only selected data reaches the lakehouse,** so traces older than the hot retention are gone. Historical analysis relies on events,
  lineage and quality results, which carry the IDs needed to join them.
- **Sampling drops most healthy traces,** so a link to an old trace can dangle. Spans also carry the `run_id`, and lineage is not
  sampled, so the investigation does not depend on a sampled trace.

## 6. Assumptions

- The architectural choices are vendor-independent: OpenTelemetry as the instrumentation standard, one shared contract, alerting on
  the hot path, and selected data in a lakehouse for historical analysis.
- Products are implementation options. The POC uses Prometheus, Tempo and Grafana, and any backend can sit behind the Collector
  (Datadog and New Relic are examples). Databricks is one option for the lakehouse layer, and nothing else in the design depends on it.
- Team names are illustrative. The principle is one named owner per scope, whatever the org chart calls it.
- One journey (purchase with recommendations) represents the pattern, and other journeys reuse the same contract.
- Reporting and the data path to the lakehouse are described and not built. The reference implementation runs the feature pipeline and the hot path only.

## 7. Rollout plan

1. **Establish the standard:** expand the reference implementation into shared instrumentation libraries and telemetry contracts.
2. **Enable adoption:** add support for other languages, CI validation and documentation.
3. **Scale and govern:** define ownership, adoption metrics, cost controls and common telemetry standards across teams.

Next: [02 · Incident playbook](02-incident-playbook.md), then [03 · Metrics, data quality and governance](03-metrics-and-governance.md).
