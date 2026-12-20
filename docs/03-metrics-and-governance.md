# 03 · Metrics, data quality and governance

How the platform measures whether the AI product is delivering value, keeps the data behind it trustworthy, and governs who can see
it. Definitions live in [`events/schema.yaml`](../events/schema.yaml).

## 1. Overview

Every product metric is anchored on a completed order (`order_placed`). Counting `app_opened` as engagement is the usual mistake: a
user who sees a broken list and leaves looks engaged. Anchoring on purchases also lets product and reliability metrics tell the same
story, which is the point of this document. The freshness of the data and the acceptance of the recommendations built on it move
together, and each one explains the other.

## 2. SLIs and alerts

Metrics detect, traces localize, logs explain, and product events show the impact on the user. Four SLIs cover the journey:

| SLI | Why |
|---|---|
| Recommendation latency (p95, measured on the device) | What the user feels |
| Order success rate | The core value |
| **Feature freshness** (age of the features when the model reads them) | The data-reliability SLI. It catches the silent failure |
| **Recommendation acceptance** (items added / items exposed, where exposed means rendered) | The product outcome. It falls when the model or its data degrade |

Latency and errors alone miss the last two. The same pattern extends to customer and operations reports (delivered on time, and
reconciled).

A metric describes and an SLO sets the target. An alert exists only when someone must act, and it goes to one named owner with a
severity and a runbook (`FeatureFreshnessSLOBreach`: sev2, data-engineering). Most metrics stay on dashboards. Severity and the
response flow are in [02](02-incident-playbook.md#2-alerts-severity-owner-and-response-flow).

## 3. Product events and metrics

### 3.1 Metric families

| Family | Metric | Guard against gaming |
|---|---|---|
| **Activation** | New user places a first order within 14 days | Time to first order |
| **Engagement** | Weekly active buyers (at least 1 order) and orders per buyer | Order success rate |
| **Retention** | Of users whose first order was in week 0, share ordering again in week 1, 4, 12 | Cohort size |
| **Feature adoption** | Share of buyers with a recommended item in an order, and time to first use | Acceptance rate |

Acceptance is where product and data meet: it reads as a product metric, and it drops when the model or its features degrade. A
recommendation goes through three states. It is **served** when the API returns the list (server side, not measured separately in the
reference implementation), **exposed** when the app renders it (`recommendations_viewed`, counted at render time, with no visibility
tracking, so exposed means rendered and not necessarily seen by the user) and **added** when the user puts it in the cart (`recommended_item_added`). A gap between served and exposed is a delivery
problem. `feature_exposed` is a different event: it records that a user saw an experiment variant.

`recommendation_acceptance_rate` = items added / items exposed. An addition is attributed to the most recent exposed list that
contained the item in the same session. Impressions and additions count once per list and item (a list ID for impressions, `event_id`
for additions), and items that reach the cart through search or browsing are not counted. The reference implementation renders each
list once and offers each item once, so these rules are defined and not exercised, and the list ID is not in the schema yet.

### 3.2 Consistent across web, mobile and backend

- One schema is the contract, and the reference implementation rejects undeclared events, properties and values.
- Typed clients are generated per platform, with contract tests in CI.
- Critical events also come from the backend (`order_placed`), and a daily check compares client and server counts.
- Each metric has one owner and one computation, in the warehouse. Dashboards read it and never recompute it.

A naming convention without enforcement is cheaper at first and drifts as soon as a second team ships events.

### 3.3 As the platform doubles

Volume, users and teams all grow, and the metrics must stay accurate and affordable. Product events are not sampled, so cost is
managed through the schema (fewer, well-designed events) and pre-computed cohort tables. Dashboards use approximate distinct counts
and official reports use exact ones. The contract and its CI checks stop definitions from drifting across teams. Late events from
offline users are recomputed in a rolling window and then frozen, and definitions are versioned, so a change in meaning starts a new
series.

## 4. Data quality

A wrong number that looks right is worse than a missing one, so quality is measured, owned and visible to whoever reads the data.

| Dimension | Check | On failure |
|---|---|---|
| **Freshness** | Age of the newest partition or feature set against its target | Alert to the dataset owner, dependent metrics marked |
| **Volume** | Events per platform against the same weekday last week | Alert, investigate the source |
| **Schema** | Share of events rejected by the contract, per app version | Rejected events go to quarantine |
| **Completeness** | Null rate on required fields, and client vs server count for `order_placed` | Table marked |
| **Accuracy** | Gold totals reconciled with the system of record | Publishing blocked, the last good version stays |
| **Lineage coverage** | Share of pipeline runs that emit a lineage event | Alert to the pipeline owner |

Three gates enforce them:

1. **Ingestion:** the event contract. An invalid event goes to a quarantine table with the reason, so it is never dropped silently and
   never blocks valid events.
2. **Silver:** expectations inside the pipeline, with a policy per rule (warn, drop the row, or fail the run).
3. **Gold:** reconciliation before publishing. A failing run keeps the previous good version, so consumers never read a half-wrong
   table. This matters most for customer reports, where a wrong number is visible outside the company.

Check results are data too. A quality table (dataset, check, status, value, `run_id`) feeds dashboards and alerts with the same owner
and severity model as everything else, and a metric built on a failing table is marked on the dashboard. These results are one of the inputs of the data path ([01](01-platform-design.md#33-hot-path-and-data-path)). The producer owns the schema,
and a breaking change is a new version with a compatibility check in CI.

## 5. Governance and privacy

### 5.1 Ownership and access

Every dataset has an owner (accountable), a steward (definitions and quality rules) and a tier that sets how strict its checks are:
tier 1 feeds alerts, customer reports or finance, tier 2 feeds operations reports and analytics, tier 3 is exploratory. Owners follow
the [scope table](01-platform-design.md#36-ownership).

| Class | Examples | Rule |
|---|---|---|
| **Restricted** | Anything that identifies a person | Never lands in telemetry or analytics. The SDK and the Collector prevent it |
| **Pseudonymous** | `user_pseudo_id`, product events | Analytics only, role-based access, audited |
| **Internal** | Spans, metrics, lineage, execution events | Engineering roles |

Access is managed in the data catalog with column tags and audit logs, and not dataset by dataset.

### 5.2 Privacy

The first control is not collecting personal data. Three layers back it up:

1. **At the source:** the shared SDK sends only allowlisted attributes, and the schema forbids email, phone, name and free text. The
   reference implementation enforces this for product events, and span attributes are not validated yet.
2. **At the Collector:** a safety net deletes denied keys and masks email addresses in any value. It does not recognize phones, addresses or names, so free text never belongs in telemetry. In the reference
   implementation the backend leaks an email on purpose and the Collector removes it.
3. **At storage:** users are identified only by a pseudonym. The reference implementation derives it with a keyed hash (HMAC) from one
   secret, which shows that no raw ID reaches telemetry. A plain hash is not anonymization. In production the identity service holds
   the mapping between a person and a random pseudonym (or a per-user key), because one global secret cannot delete one person.

A deletion request removes that person's mapping (per-user crypto-shredding), so the pseudonymous history can no longer be tied to
them, and tables that must not keep the history delete the rows by pseudonym. Destroying the global secret is a separate control, for
retiring a whole dataset. A pseudonym is still personal data while it can be linked back, so unlinkability is checked together with
the other identifying fields, and this design needs a privacy review.

### 5.3 Retention

Retention is set per layer and class: bronze is short, silver is medium, gold aggregates are long, and hot telemetry lasts days.
Lineage lets an owner see the consumers before changing anything, and schema and metric changes are versioned and recorded next to
the definition.

## 6. Cost

Telemetry cost is volume x cardinality x retention. Tail sampling keeps every error and slow trace plus a baseline, and product
events are never sampled. Metric labels are an allowlist with no IDs or raw URLs, because cardinality is what most often inflates the
bill. Retention follows the tiers above. Every service and job carries an owner tag, so cost is reported per team (from the platform's
billing data) with a budget alert at 80 %, and pipeline cost is compared with the value of the feature it
produces.

## 7. Evaluating a product change

A change can come from any layer. A faster model, a new checkout screen and a backend refactor all end up in acceptance, order success
or latency, so they are evaluated with the same metrics and tied to the data by two fields: the **version** of what changed, and the
**cohort** a user was in.

| Change | Tied to the data by | Evaluated by |
|---|---|---|
| **Ranking model** | `model.version` on the span, `experiment.cohort` in baggage | Controlled test, split by user |
| **Mobile or web app** | `app_version` on every product event (`app.version` on the root span), `feature_exposed` when the user sees it | Controlled test behind a flag. For a forced release, compare versions |
| **Backend or API** | `service.version` on every span, a deploy recorded as an execution event | Gradual rollout (canary) against the old version on the same traffic |
| **Data pipeline** | `run_id` and dataset version, a release as an execution event | Freshness and correctness checks on the new run before it replaces the old one |

For every change:

- The hypothesis, the primary metric and the guardrails are written first. The guardrails are the SLIs from section 2, so a change
  that wins on its metric and breaks a guardrail does not ship.
- A deploy, a model release or a flag change is an execution event ([01](01-platform-design.md#32-execution-events-as-data)),
  so "what changed?" is a query.
- Users are assigned by `user_pseudo_id` and always see the same variant. `feature_exposed` is logged once, when the user sees the
  change, and the variant travels in trace baggage, so latency and errors can be filtered by variant.
- Sample size and duration are set in advance, and the split is checked (is it really 50/50?) before reading results.

When users cannot be split (an infrastructure change, a forced app update), the evaluation is observational: compare by version or
before and after. That is weaker evidence, because app versions are adopted by different kinds of users and a before and after
comparison also catches the week's other changes, and the decision says so.

## 8. What is implemented

| Status | What |
|---|---|
| **Implemented** | Event contract validation at emission (declared events and properties, required fields, types, enum values, values that look like an email). Atomic, idempotent feature updates in the worker. Personal data removal in the Collector. Allowlisted span-metric labels. `model.version`, `app_version` and `experiment.cohort` carried on the signals |
| **Simulated** | The acceptance counter, emitted by the simulated app (a list counts as exposed when rendered). The pseudonym, derived from one HMAC secret |
| **Designed, not built** | Ingestion that sets `received_ts` on events. The activation, engagement, retention and adoption metrics (defined in the schema, not computed). The order success SLI (the reference implementation has no metric or alert for it). Quarantine, expectations, reconciliation and the quality table. Per-user pseudonym mapping and deletion. Retention tiers, cost attribution and cardinality budgets. Server-side `order_placed` and its daily comparison. `service.version` and deploy records as execution events |
| **Declared, not emitted** | `feature_exposed`, in the schema without a producer |

Metric definitions and thresholds are a starting set, to confirm with product analytics and the owning teams. The definitions do not depend on a specific warehouse.
