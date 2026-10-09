# Engineering Insights — delivery architecture

Status: proposed architecture for [Engineering Insights (EI-E1)](https://github.com/aws-e/adp/issues/7295), not a deployed service. The [overview](agentic-engineering-insights-overview.md) defines the six outcome metrics and product boundary; the [lineage schema](lineage-schema.md) defines their evidence records and joins. This document traces how those records reach the scorecard and, eventually, the systems that plan and control work. **Current** means an existing ADP source or integration, not an available Insights pipeline. **Target** means work still subject to its owning story and the relevant review or live gate.

Wave 1 has filed delivery stories. EI-E1 owns the later-wave goals, but the W2–W5 delivery story IDs have not been assigned in its [issue map](https://github.com/aws-e/adp/issues/7295); they are marked **story pending** below rather than given invented IDs. EI-D01 owns this documentation, not the implementation of those later waves.

```text
ADP / tracker / CI producers → bounded export + emitter → project Evidence Lake
    → evidence store + catalog → metric engine → scorecard + data-trust panel
    → policy-gated reverse-ETL publishers → work trackers / PMO tools / ADP Control
```

## 1. Produce and emit lineage

**Current:** ADP already records engine decisions, PR bindings, deployment and evaluation receipts, task boards in Git, and model-call usage. Source trackers and CI systems hold their own events. These sources do not yet make a joined Insights feed. The [CI artifact bucket](ci-artifact-storage.md) holds diagnostic artifacts; it is not the generic Insights Evidence Lake or analytics store.

**Target (EI-S01, EI-S02, EI-S02b, EI-S03, EI-S04, EI-S05; EI-C01):** Enriched task boards bind acceptance criteria to commits (EI-S01); typed node lineage and labels replace issue-body lineage comments in the flow plan, with UI chips and prompt projection delivered separately (EI-S02 and EI-S02b). Flows bind to the registered `project_id` (EI-S03). A bounded read-only gateway export exposes engine-owned decisions and receipts; the `modules/insights` emitter combines those with boards at the merged revision, maps them to records, and publishes by cursor (EI-S04). The distiller makes delivery records from emitted evidence, not direct engine table reads (EI-S05). The module and its pipeline are EI-C01. Related producers #7269 (tool audit/cost), #7293 (deployment receipts) and #1461 (agent activity) provide evidence as their own work lands; they are not dependencies that imply an implemented Insights feed.

Emissions carry the lineage schema's standard scope, source, event identity and provenance. EI-S04 proposes idempotency on `source_event_id`, replay by cursor range, per-day manifests and quarantine with a reason and coverage count when the flow's project cannot be resolved. A record with missing or ambiguous identity is not silently assigned to a different project.

### Lineage v1 contract

The first producer wave shares [versioned JSON Schemas](../../modules/insights/schemas/README.md)
for Story, Task, Commit/Pull Request, Deployment and Test Run records. Their
standard project/sourcing envelope is defined by [lineage section 3.0](lineage-schema.md#30-standard-fields-on-every-record),
and each record's own fields by sections 3.3, 3.4 and 3.6–3.8. Quarantined
events retain the standard fields and a reason as required by section 6.1.
The validator checks five example records in CI and reports a missing project
scope as a validation failure. CI also checks each schema field against its
designated source section, rejecting undocumented fields; changes to the source
design document trigger the same check. `schema_version` is fixed to `1.0`; adding a
different record shape requires a new schema version rather than changing the
meaning of v1. Later emitters consume these files; this change adds no emitter
or deployed service.

The [worked fixtures](../../modules/insights/schemas/README.md) use a public
closed story as context. Its deployment example is synthetic and must not be
interpreted as observed rollout or live acceptance.

## 2. Resolve identity and bind the Evidence Lake

**Current:** The existing gateway supplies tenant authority and some delivery identifiers; ADP does not yet have a complete project-bound Insights lineage feed. The [project-registry design (#5411 §11)](https://github.com/aws-e/adp/issues/5411) specifies where each ID originates and how projects own their source connections. A design in an issue is not proof that the registry or project binding is deployed.

**Target (EI-S03, EI-S04, EI-S00; #5411 §11):** The project registry, not Insights, mints the stable `project_id` and records product, optional initiative and business-case relationships and supporting-system connections. Tracker, CI and delivery sources retain their source-native identifiers. Flows inherit a single registered project; emitted facts carry `tenant_id` and `project_id`, plus story/task/source identifiers as applicable. Product, initiative and funding context is resolved from dated relationship records at the event's effective time, retaining `mapping_version`, rather than copied onto each event. Unknown projects are quarantined; optional `initiative_id=not_applicable` is not an error. A source connection or matching product name never extends access to another project.

**Target (EI-S04; EI-C01 for the wave-1 module; EI-E1 W2 store story pending):** The emitter publishes versioned JSON Lines records and manifests into the project's Evidence Lake namespace, `assurance/v1/tenant=<tenant>/project=<project>/insights/<record_type>/dt=<day>/`, with a separate quarantine prefix. EI-S04 describes an interim bucket/prefix; the later dedicated store must not be mistaken for an existing service. An object key supplied by an uploader does not confer authority to publish there.

## 3. Store, catalog and compute results

**Current:** ADP's operational tables and private diagnostic artifact storage are not an Insights evidence catalog, cross-source linker or computed ROI scorecard. Existing receipts can be inspected at their sources, subject to their existing access controls.

**Target (documentation: EI-D01; delivery: EI-E1 W2 store/catalog story pending):** The Insights-owned evidence store retains immutable source records, revisions and manifests under the project boundary; a queryable catalog (the [lineage storage proposal](lineage-schema.md#8-storage-on-aws) describes Iceberg/S3 Tables and Athena-class views) exposes accepted records, quarantined records and mapping versions. Transactional project grants, connection state, idempotency and publisher state belong in the operational control plane rather than in analytics tables. Insights readers consume emitted records and authorized source-connection evidence, **never engine or gateway tables directly**.

**Target (documentation: EI-D01; delivery: EI-E1 W3 metrics/scorecard stories pending):** Link the story to its tasks, calls, PRs, tests, deployment and incidents. Calculate the [six outcome metrics](agentic-engineering-insights-overview.md#61-layer-1-the-six-outcome-metrics-in-the-ai-roi-scorecard) using their stated denominators and evidence windows, with detail and agent/cohort comparisons. The scorecard UI reads those versioned views and the relevant business-case targets; it does not calculate spend by counting tokens or claim a production result from a merge. Every rendered number has an adjacent data-trust state (source freshness, coverage, link rate, reconciliation and mapping version). Suppress a number below its trust floor rather than displaying an apparently precise but unsupported value. Team/cohort reporting is the default, not developer ranking.

## 4. Publish results back to planning and Control

**Current:** The [overview's Control feedback](agentic-engineering-insights-overview.md#72-feeding-back-into-control) describes intended decisions, not deployed reverse-ETL publishers. Jira, Linear, GitHub Issues/Projects and PMO tools remain systems of record for human-entered plans and status; ADP does not currently push an Insights scorecard into them.

**Target (documentation: EI-D01; delivery: EI-E1 W4 reverse-ETL stories pending):** Connection-scoped publishers use the project's registered source connections and explicit publisher grants to write selected, versioned facts to work trackers (actual lead time, cost-to-date, rework state and evidence links on stories; governed epic roll-ups), PMO/portfolio tools (initiative ROI and forecast versus business case), and ADP Control (budget history, quality signals and risk-class autonomy inputs). A mapping specifies allowed destination fields and `mapping_version`; each write is policy-gated, field-scoped, idempotent and auditable, with the data-trust state beside the pushed value. Never overwrite a human-entered field without a recorded policy. Revoking a connection or grant stops subsequent writes; reversible write-back must preserve tracker ownership of intent. See the [overview §7.2](agentic-engineering-insights-overview.md#72-feeding-back-into-control) for the decision feedback, distinct from direct scorecard presentation.

## 5. Module and trust boundary

**Current:** [`modules/engineering-insights/`](../../modules/engineering-insights/README.md) is an earlier shared-capability proposal, not the EI-E1 implementation module. Gateway and other producers own their operational data. No Insights pipeline or dedicated `modules/insights` service is available merely because these documents describe one.

**Target (EI-C01; EI-S02, EI-S03 and EI-S04 for bounded gateway changes; EI-E1 W2–W4 stories pending):** The EI-E1 [module-boundary decision 8](https://github.com/aws-e/adp/issues/7295) places every Insights-specific service, job, schema, Terraform resource and pipeline in `modules/insights`, with its own CI, `deploy.sh` and engine-contract deployment pipeline. Gateway changes are limited to lineage/labels on its own plan models (EI-S02), `project_id` on flows (EI-S03) and a bounded, read-only export endpoint (EI-S04); Insights does not reach into gateway/engine tables. Downstream integrations use explicit interfaces, not hidden shared database access. The older shared-capability design remains useful for external-project publishing and isolation rules, but its proposed module path is not the EI-E1 delivery location.

**Target (EI-C01, EI-S03, EI-S04; EI-E1 W2–W4 access stories pending):** Authenticate producers, exports, queries and publishers against the tenant and registered project. Scope objects, catalogs, caches, grants and exports to that boundary; require access to each project for an aggregate. Source-provided IDs, bucket keys, labels and untrusted issue content cannot authorize a read or write. Quarantine failed validation and expose coverage gaps; restrict individual evidence, raw transcripts and sensitive cost details. Apply least privilege to service identities and Evidence Lake prefixes. Agents do not receive AWS roles; each owning component deploys via its existing authorized pipeline.
