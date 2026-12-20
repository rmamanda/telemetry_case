# 02 · Incident response: from alert to cause to fix

How an engineer uses the platform's telemetry to find and fix a failure. Every step below was run against the reference
implementation (`make up`), and the numbers come from a local run.

## 1. Overview

Every incident follows one loop, and the signals hand over to each other through the shared IDs described in
[01](01-platform-design.md#35-following-a-request-across-layers).

```
Detect (metrics)  →  Localize (traces)  →  Explain (logs and lineage)  →  Verify (metrics and product outcome)
```

Two failures are reproduced, and they are detected in different ways:

| | Silent failure | Loud failure |
|---|---|---|
| What breaks | The pipeline stops refreshing user features | A new ranking model version is slow |
| Inject | `make break-pipeline` | `make break-model` |
| Errors | **None** | None, only slow |
| Caught by a classic latency or error alert | **No** | Yes |

The silent failure is the reference case. A dashboard of "is it up and fast" stays green while users get worse recommendations, and
only the freshness SLI and the product metric see it.

## 2. Alerts: severity, owner and response flow

### 2.1 Severity

Severity is set by user impact, not by technical cause. Response targets for each level are to be defined with the owning teams.

| Severity | Meaning | Who is notified | Response target | In the reference implementation |
|---|---|---|---|---|
| **SEV1** | Core flow broken: users cannot order | Page the owner immediately, incident declared | To be defined | None. Example: order success SLO breach |
| **SEV2** | Core flow works, but quality or speed is degraded for many users | Page the owner's on-call | To be defined | `RecommendationLatencySLOBreach`, `FeatureFreshnessSLOBreach`, `RecommendationAcceptanceDrop` |
| **SEV3** | Early warning, no user impact yet | Ticket in the owner's queue | To be defined | `PipelineBacklog`, `PipelineDeadLetters` |

### 2.2 Alert contract

Every alert carries `severity`, `owner`, `scope` and a `runbook` link, and a lint rejects any alert missing one (planned as a CI check, and a review checklist
today). An alert with no owner or no action to take is removed. A runbook says what to check first and what to rule out. The owner of each scope is in the [ownership table](01-platform-design.md#36-ownership).

### 2.3 Response flow

1. The alert is routed by `owner` to that team's on-call (SEV1 and SEV2 page, SEV3 opens a ticket). In production the incident tool
   would group alerts caused by the same problem into one incident. This is a proposed process, and the reference implementation does
   not group alerts.
2. The owner acknowledges and triages on the dashboard.
3. If the cause sits in another scope, the owner hands over to that scope's owner with the trace link.
4. SEV1, or any SEV2 that crosses two or more scopes, becomes a declared incident: a channel, one incident commander, regular updates.
5. Mitigate first (roll back, unblock), then fix the root cause.
6. Verify that the user outcome recovered, then close.
7. SEV1 and cross-scope SEV2 get a postmortem and a root cause analysis. It records the timeline, the root cause, why no alert
   caught it earlier, and the action items, each with an owner.

The **first responder** is the on-call of the team that owns the alert. When several alerts from different teams belong to one
incident, the coordinator is the owner of the alert closest to the user (an outcome alert before a cause alert), and the **fix owner**
is the scope that triage points to. The coordinator stays in charge until the fix owner acknowledges. This rule is an initial
proposal, to validate with the teams.

In the silent failure below, `FeatureFreshnessSLOBreach` (data-engineering) and `RecommendationAcceptanceDrop` (product-analytics)
fire together. Product analytics coordinates, because acceptance is closest to the user. Triage points to the pipeline, so data
engineering becomes the fix owner.

### 2.4 Incident tooling

The reference implementation stops at detection, with the routing labels in place. In production, `owner` maps to the on-call
schedule, and the incident tool (incident.io, Datadog Incident Management or Grafana IRM) opens the channel with the dashboard and
the trace search attached. Tracked from there: time to detect, time to resolve, and how many incidents an alert caught before a user
did.

An agent such as [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) could start from the alert and query Prometheus, Grafana and
Tempo (which ships an MCP server) to propose a cause. It would work from what this design already produces: alerts with `owner`,
`severity` and `runbook`, and the `trace_id` and `run_id` that join system and data signals. It supports the first responder and does
not replace ownership or the decision to mitigate.

## 3. Silent failure

`make break-pipeline`: the pipeline stops refreshing features and nothing errors.

| | Healthy | Pipeline stopped |
|---|---|---|
| Recommendation acceptance | 72 % | **31 %** |
| Feature age (p95) | 2 s | **99 s and growing** |
| Queue depth | 0 | **236 and growing** |
| Latency (p95) / errors | ~100 ms / 0 | ~96 ms / **0** |

Feature age grows one second per second while the pipeline is stopped, so the number depends on when it is read. The table reads the
p95 about 100 s after the stop. Tools: Grafana `localhost:3000` (dashboard, and Explore with the Tempo data source for traces) and
alerts at `localhost:9090/alerts`.

### 3.1 Detect

Three alerts fire, each with an owner: `FeatureFreshnessSLOBreach` and `PipelineBacklog` (data-engineering), and
`RecommendationAcceptanceDrop` (product-analytics). The latency alert stays quiet, so there is no evidence of latency degradation in
the API or the model.

### 3.2 Triage on one screen

Errors 0 %, latency flat, **feature age climbing, queue growing, acceptance falling**. Nothing points to the API or the model, and
the signals point to old features, that is, to the pipeline or its input.

### 3.3 Localize with a trace

A TraceQL query in Grafana Explore (data source Tempo) finds the affected traces:

```
{ resource.service.name = "ml-service" && name = "features.lookup" && span.features.stale = true }
```

One affected trace (the network spans are left out):

```
mobile-app-sim   user.action.view_recommendations    80 ms
  backend-api    GET /recommendations                74 ms
    ml-service   POST /rank                          65 ms
      features.lookup   features.age_s=49.6  features.stale=true
                        features.source_run_id=8b84f805-a26a-4c02-b141-b933b3dff409
      ml.rank           model.version=2026.12-a      62 ms
```

Detection comes from the metrics (feature age and acceptance). The traces that sampling keeps help locate the cause, and not every
affected recommendation has a trace to inspect: this one was kept by the baseline. Every span is fast and returns `200`. The abnormal value is `features.age_s`, and the span names the pipeline run that produced the
data. This request was made about 50 s after the last successful run, which is why its age (49.6 s) is below the p95 in the table.

### 3.4 Explain with lineage and logs

The `run_id` leads into the lineage events of that run:

```
START    20:38:50  job=user_feature_refresh  run_id=8b84f805-...
COMPLETE 20:38:50  job=user_feature_refresh  run_id=8b84f805-...   ← last successful run
FAIL     every 5 s from then on             errorMessage="upstream partition has not landed (simulated)"
```

In the reference implementation the worker checks a fault flag before each read. While it is set, the worker consumes nothing: every
5 s it logs `consumer paused` and emits a FAIL lineage event with a new `run_id` that belongs to no order, and the queue keeps
growing because orders still arrive. The reason in the event is a fixed string of the simulation. As far as the telemetry shows, the
refresh is not running and the model keeps serving the last features it had. Why an upstream input is late is a question for its
owner, and this telemetry does not answer it. In production, upstream dependencies should emit structured failure reasons when they
are available, and the pipeline would carry them in its lineage and logs.

### 3.5 Fix and verify

Unblock the pipeline (`make heal`; in production, land the missing partition and let the backlog drain). The incident closes when the
user outcome recovers, not when the process restarts: 90 s later acceptance was 73 %, feature age 2 s and queue 0.

### 3.6 Root cause and follow-up actions

In the simulation the root cause is the stopped refresh, and the telemetry cannot go further upstream. Restarting it ends the incident, and
the actions below address why it went unnoticed and what the user saw meanwhile:

1. A freshness SLI for every feature set, owned by the team that produces it.
2. Serve `personalization=fallback` when features are too old, instead of silently serving stale data.
3. A pipeline health check that exercises "consume and write", not only "process is up".

## 4. Loud failure

`make break-model`: a new model version (`2026.12-b`) is slow. The latency alert fires (p95 4.8 s), errors stay at 0, acceptance dips
to 48 %, and in Tempo the slow span is `ml.rank` (`{ name = "ml.rank" && span.model.version = "2026.12-b" }`). Feature age is normal,
so the signals do not point to the data. Commerce backend (first responder) hands over to ml-platform, which rolls back the model. It
is the same loop with a different signal pointing to the cause.

## 5. What is implemented

| Signal or integration | Status | Detail |
|---|---|---|
| Traces | Implemented | OpenTelemetry spans through the Collector into Tempo, searched with TraceQL |
| Metrics | Implemented | Span-derived and application metrics in Prometheus, alert rules, Grafana dashboard |
| Logs | Partial | Structured JSON with `trace_id`, written to the container output and read with `make logs-trace`. No log backend |
| Lineage | Simulated | OpenLineage-shaped events written as log lines. No lineage backend |
| Alerts | Partial | Rules with severity, owner, scope and runbook. No routing, paging, incident grouping or incident tool |
| Assisted investigation | Partial | Tempo's MCP server is enabled and answers (a preview feature upstream). HolmesGPT is not integrated |
| Reports | Design only | No reporting tables in the reference implementation |

The reference implementation has no SEV1 alert, because the injected failures do not stop orders. Production baselines differ from the
numbers of this local run.
