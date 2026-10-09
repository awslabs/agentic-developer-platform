# Agentic Engineering Insights — Lineage Schema

**Purpose:** the detailed lineage design supporting the [Agentic Engineering Insights overview](agentic-engineering-insights-overview.md). Start with the overview's [high-level lineage](agentic-engineering-insights-overview.md#53-lineage-at-a-glance), then use this document for proposed record fields, identifier sources, relationships and validation checks.

**Status:** proposed record design, not a deployed API or a final machine-readable contract. The overview owns the [six scorecard metric definitions](agentic-engineering-insights-overview.md#611-exact-definitions-and-collection-methods) and [data-trust rules](agentic-engineering-insights-overview.md#64-layer-4-data-trust-shown-next-to-every-number). Section 7 here maps those metrics to evidence. Identifier encoding, adapter contracts and the implementation questions in section 10 require confirmation. The shared service's [tenant/project authority and initial scope](README.md#product-boundary-and-ownership) also apply; these outcome extensions do not establish that the service implements them today.

**Scope:** software delivery only. Cost comes from the AI Budget Controller. Business results such as checkout conversion stay in product analytics and arrive only as a read-only feed linked by Release ID.

---

## 1. Design principles

1. **Use the IDs your tools already create.** Jira keys, Git SHAs, Git tags and full test names go in unchanged. Our system only generates an ID where no tool does, for example Task IDs for desktop sessions.
2. **Identity is stable and scoped.** Preserve source-native identifiers and qualify them by tenant, project, source connection and entity type. Identical Jira keys, PR numbers or test names in separate sources must not collide. When a human-readable key changes, retain the stable source identity and an alias history.
3. **Parents are links, not parts of the ID.** `PROJ-123` does not contain its epic. Stories move between epics, so the link is stored with the dates it applied.
4. **The Story joins work and outcomes.** Metric denominators remain distinct: lead time and rework use story cohorts, change failure rate uses deployments, and throughput, unit cost and human effort use team-period totals. Recompute aggregates from their underlying populations; do not sum rates or medians.
5. **Records are append-only.** Corrections are new records. Nothing is edited in place, so any number can be traced back and recalculated.
6. **Every record carries its source and arrival time.** This lets the data trust panel show how complete and how fresh the data is.
7. **Product and initiative describe business context.** `product_id` identifies an enduring product or service. Optional `initiative_id` identifies a delivery project. `project_id` retains its existing meaning: the Insights evidence and access boundary. Product and initiative membership cannot grant access to another Insights project.

---

## 2. The model at a glance

```text
SCOPE AROUND EVERY RECORD
Tenant + Insights Project

BUSINESS CONTEXT AND EXECUTION
Product → Initiative / delivery project (optional) → Epic → Story → Task
Product → Epic                         (when no initiative is used)
Business Case ── funds ──→ Initiative and/or Epic
Task → Call record (cost, tokens)
Task ↔ Commit SHA ↔ Pull Request
Human effort records → Task / Story / Team reporting period

ACCEPTANCE AND QUALITY
Story ↔ Scenario ↔ Test → Test Run (each attempt retained)
Commit SHA + Build → Test Run, Coverage, Scan finding
Pull Request → Review, Quality gate result

PRODUCTION AND LATER OUTCOMES
Story ↔ Release → Deployment (per environment) → causally linked Incident
Release / feature reference → Product analytics outcome feed

MODEL EVALUATION
Eval ID → Eval Run → Model version + dataset/prompt versions
```

The business path is a simplified reading view. Product/initiative and funding relationships can be many-to-many and are stored as dated links. See section 4 for cardinalities, attribution and aggregation rules. Tenant + Insights Project scopes every endpoint, including product and initiative records.

**The two joins that matter:**
- **Story ↔ Scenario:** links what was asked for to what was tested.
- **Commit SHA:** links the work that produced the code (Task) to the quality results on that code (Test Run, scans, reviews).

---

## 3. Entities and fields

Every record also includes the standard fields in section 3.0. The [overview's system-of-record table](agentic-engineering-insights-overview.md#55-recommended-systems-of-record-for-a-typical-enterprise) identifies the recommended authority for each ID. Source columns below describe where the proposed fields originate or how adapters obtain them; branch names, tags and copied fields must resolve to the configured authority. Section 3.11 records the onboarding choices.

### 3.0 Standard fields (on every record)

| Field | Type | Notes |
|---|---|---|
| `tenant_id`, `project_id` | string | Resolved by the shared service from current authority. `project_id` means the Insights evidence/access boundary; a delivery project uses `initiative_id`. Values supplied in a report cannot grant access |
| `source_connection_id` | string | Registered source namespace within the authorized project |
| `source_system` | string | e.g. `jira`, `github`, `gateway`, `ci`, `pipeline` |
| `source_event_id` | string | Source delivery/event ID. For snapshot APIs, include an immutable source revision or change marker so later updates are not discarded as duplicates |
| `event_time` | timestamp (UTC) | When it happened in the source |
| `ingested_at` | timestamp (UTC) | When it arrived |
| `schema_version` | string | Version of this schema |
| `team_id` | string or unknown | Dated ownership mapping at event time; missing ownership remains a coverage gap |
| `cohort` | string or unknown | Registered rollout assignment, e.g. `baseline`, `wave-1`, `not-onboarded`; missing assignment is not inferred as baseline |

Identifiers in the following tables are source-native examples. Canonical lookup and join keys include `(tenant_id, project_id, source_connection_id, entity_type, source-native ID)`. Cross-source relationships store both qualified endpoints. Source IDs and shared-service run IDs remain distinct and are mapped explicitly. Exact serialized key formats and per-entity required fields remain adapter-contract decisions.

Product and initiative context is resolved through versioned relationships, rather than requiring every raw test or call event to repeat it. Derived records can expose `product_ids`, optional `initiative_ids`, `business_case_ids`, `context_mapping_version` and `attribution_status`. Preserve the qualified references behind those display fields. Missing product mapping is `unknown`; an initiative deliberately not used is `not_applicable`. A source tracker project can be retained as `source_project_id`; it must not overwrite the Insights `project_id`.

### 3.0.1 Product

| Field | Example | Source |
|---|---|---|
| `product_id` | `PRD-CHECKOUT` | Stable product/service catalog identifier, or registered identity where no catalog exists |
| `name` | Checkout | Product/service catalog |
| `owner_team_id` | `TEAM-COMMERCE` | Dated ownership mapping |
| `lifecycle_status` | `active`, `retired` | Product/service catalog; identity remains stable after retirement |

Product represents the enduring customer or internal capability. Its links to initiatives and epics live in the relationship records in section 4. A product may span repositories, teams and separately authorized Insights projects; cross-project comparisons require explicit mappings and access to every included project. A shared product label never merges evidence or permissions automatically.

### 3.0.2 Initiative (optional delivery project)

| Field | Example | Source |
|---|---|---|
| `initiative_id` | `INIT-2026-014` | Portfolio/delivery tracker or a registered mapping |
| `name`, `objective` | Checkout modernisation; improve saved-card checkout | Portfolio/delivery tracker |
| `status`, `owner_team_id` | `in_progress`, `TEAM-COMMERCE` | Dated tracker/ownership records |
| `planned_start_at`, `planned_end_at`, `completed_at` | Dates or unknown | Tracker; actual completion remains distinct from the plan |

An initiative groups work for a defined delivery objective and can span products. Omit this grouping for routine product work and link Product directly to Epic. The Business Case Registry links funding and outcome targets to the initiative or to individual epics through scoped relationship records.

### 3.1 Business Case

| Field | Example | Source |
|---|---|---|
| `business_case_id` | `BC-2026-014` | Existing investment approval system; retained by the AI Business Case Registry. The Registry owns it only when no existing authority is designated |
| `name` | Checkout and payments | Authoritative investment record, referenced by the Registry |
| `funding_code` | SAP WBS element | Finance ERP, e.g. SAP or Oracle; referenced by the Registry |
| `unit_of_work` | `story` | Registry |
| `metric_pack` | `software_delivery_v1` | Registry |
| `targets` | per core metric | Registry |
| `boundary` | `release`; business results from product analytics | Registry |

Funding targets are recorded as qualified Business Case → Initiative/Epic relationships. One case can fund several targets, and a target can have several cases. Preserve direct and inherited funding provenance so the same allocation is not counted twice.

### 3.2 Epic

| Field | Example | Source |
|---|---|---|
| `epic_id` | `CHK-12` | Jira / Linear / GitHub |
| `title` | Checkout redesign | Tracker |
| `product_ids`, `initiative_ids`, `business_case_ids` | Qualified references; initiative list may be empty | Derived view of dated product, initiative and funding links; inherited and direct sources retained |
| `status`, `owner` | | Tracker |

### 3.3 Story

| Field | Example | Source |
|---|---|---|
| `story_id` | `PROJ-123` | Tracker |
| `title` | Add saved cards | Tracker |
| `size` | `M` or story points | Tracker |
| `assignee` | developer or agent identity | Tracker |
| `status` | `in_progress`, `done` | Tracker |
| `risk_class` | `payments-core`, `ui`, `tests` | Tracker label; used by autonomy rules |
| `type` | `feature`, `bug`, `cve-fix`, `fix-of` | Tracker |
| `fixes_story_id` | optional | Tracker link; used for rework |

### Delivery-flow node metadata (EI-S02)

The delivery-flow engine can now carry **optional context**, not a verified
Insights story record: each executable node's typed `lineage` block may contain
`story_id`, `size`, `type`, `risk_class`, `fixes_story_id`, `team_id`, and
`cohort`. Each supplied value must be a non-blank string of at most 128
characters; unknown fields are rejected. Optional `epic_id` belongs on the
plan's `epic_metadata` entry, not on a derived epic node. Neither field
establishes tracker identity, registry membership, or an Insights project
permission boundary. In particular, a node's declared `risk_class` is not a
verified policy classification: existing autonomy rules do not use node labels
or this untrusted lineage block to grant authority.

Nodes may also carry `labels`, a context map of at most 16 entries with keys
from the checked-in [controlled vocabulary](../../modules/gateway/src/orchestration/lineage_vocabulary.yaml)
(at most 32 characters) and non-blank string values (at most 128 characters).
`lineage_invalid`, `labels_too_many`, `label_key_unknown`, and `labels_invalid`
name invalid metadata in preview/revision validation; malformed lineage shapes
receive a named HTTP 422 schema error. Accepted metadata is stored on the
node row and appears in draft preview and the flow graph's node read model;
metadata-only revisions change the plan hash, not the acceptance gate. Plans
without metadata remain valid. UI chips, worker-prompt projection, and value
registry lookups are separate increments; this block does not by itself make
the later outcome metrics available.

### 3.4 Task (the unit of work that runs)

A Task is **one developer session on the desktop, or one agent run in the cloud**. Directly attributed call cost links through tasks to a story. That story-lifetime drill-down is distinct from EI-05, which includes all in-scope team-period cost, shared allocations and unfinished work. A Jira sub-task is a planning item; it can link to several execution tasks and must not serve as the ID for repeated runs.

| Field | Example | Source |
|---|---|---|
| `task_id` | `TSK-7f3a…` | Stable execution identity generated by the gateway or agent platform; mapped to the source session/run ID |
| `story_id` | `PROJ-123` | Branch name (Stage 1); dispatch (Stage 2+) |
| `executor_type` | `human_session`, `cloud_agent`, `workflow_step`, `nightly_agent` | Gateway / platform |
| `executor_id` | developer or agent identity | Identity provider / platform |
| `session_id` / `agent_run_id` | | Coding tool / ADP Task API |
| `model_ids` | models used | Gateway |
| `started_at`, `ended_at`, `active_minutes` | | Gateway / platform |
| `outcome` | `pr_opened`, `abandoned`, `killed_by_limit` | Platform |
| `transcript_ref` | pointer only | Separate restricted store |

Session duration and `active_minutes` alone do not establish complete human delivery effort. Use the effort evidence in section 3.10, with an approved estimation method and overlap removal.

### 3.5 Call record (cost)

| Field | Example | Source |
|---|---|---|
| `call_id` | | Gateway |
| `provider_request_id` | optional source-native reference | Model provider response or invocation evidence; retained separately from the gateway's call ID |
| `task_id`, `story_id` | | Gateway |
| `model_id`, `serving_path` | `bedrock` or `hyperpod` | Gateway / router |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` | | Gateway |
| `estimated_cost_usd` | | Gateway price table |
| `reconciled_cost_usd` | | AI Budget Controller, after the daily CUR check |
| `budget_scope` | `story` or `personal_allowance` | Budget Controller |
| `decision` | `allow`, `alert`, `stop` | Budget Controller |

### 3.6 Commit and Pull Request

| Field | Example | Source |
|---|---|---|
| `commit_sha` | | GitHub |
| `task_id`, `session_id` | from commit trailer | Coding tool adds the trailer |
| `story_id` | from branch or PR title | GitHub |
| `authored_by_type` | `human`, `agent`, `mixed` | Trailer / platform |
| `pr_id`, `merged_at`, `reverted_by_pr` | | GitHub |
| `lines_added`, `lines_removed`, `files` | | GitHub |

### 3.7 Release, Deployment, Incident

| Field | Example | Source |
|---|---|---|
| `release_id` | `REL-2026.11.2` | Designated release registry or governed repository release record; a tag or pipeline propagates that identity under the configured authority |
| `story_ids` | stories shipped | Calculated from commits in the release |
| `deployment_id` | | Pipeline |
| `environment` | `test`, `staging`, `canary`, `prod` | Pipeline |
| `result` | `success`, `failed`, `rolled_back` | Pipeline |
| `incident_id`, `caused_by_deployment_id`, `opened_at`, `resolved_at` | | Incident tool |

A release does not sit above an epic. A story can appear in several releases; record which successful production deployment first satisfies its complete acceptance criteria. Release views aggregate the relevant evidence using each metric's denominator, not by summing story-level rates.

### 3.8 Scenario, Test, Test Run

| Entity | Field | Example | Source |
|---|---|---|---|
| Scenario | `scenario_id` | `SCN-0042` | Stable Gherkin tag or test management identity; story membership is a separate link |
| | `story_ids` | many-to-many | Tag on the scenario |
| | `type` | `acceptance`, `regression` | |
| Test | `test_id` | `checkout/saved_cards_test.py::test_expired_card` | Test framework full name |
| | `scenario_ids` | many-to-many | Versioned test annotations or mapping records |
| | `layer` | `unit`, `integration`, `e2e` | |
| Test Run | `test_run_id` | opaque run/attempt record ID | CI/adapter identity qualified by build attempt, job, full test instance and retry; build + short test name alone is insufficient |
| | `test_id`, `commit_sha`, `build_id`, `environment` | | CI report (JUnit XML) |
| | `result`, `duration_ms`, `retry_index`, `initial_result` | Preserve every attempt; a pass after a failure is a retry recovery signal, with flakiness classification recorded separately | CI |
| | `report_ref` | raw file in S3 | CI upload |

### 3.9 Other quality records

| Entity | Key fields | Linked by |
|---|---|---|
| Coverage | `build_id`, `commit_sha`, `line_coverage`, `delta_vs_base` | Commit SHA, PR |
| Scan finding | `finding_id`, `tool`, `severity`, `opened_at`, `closed_at` | Commit SHA, PR |
| Review | `review_id`, `pr_id`, `reviewer_type` (human / agent), `decision`, `review_minutes` | PR |
| Quality gate result | `gate_id`, `pr_id` or `deployment_id`, `result`, `reason` | PR or Deployment |
| Eval | `eval_id`, `dataset_version`; per run: `model_version`, `prompt_version`, `score` | Model version, Story (where relevant) |

### 3.10 Evidence for human effort and allocated cost

These proposed records support EI-05 and EI-06 in the overview. Their adapter schemas remain to be implemented.

| Record | Required evidence | Purpose |
|---|---|---|
| Human effort estimate | `effort_record_id`, restricted actor reference, `team_id`, work links where available, activity type, interval or sampled period, estimated active minutes, `method_version`, coverage and uncertainty | Cover planning, implementation, prompting, supervision, review, validation and correction; deduplicate concurrent intervals and allocate effort only once |
| Non-call cost allocation | `cost_allocation_id`, period, `team_id`, amount, currency, cost category, invoice/ledger reference, `allocation_policy_version`, reconciliation status | Include licences, desktop/runtime and shared platform costs once, without adding invoices to the same metered usage again |

Retain unlinked in-scope cost and effort in team-period totals, expose their missing work links, and withhold conclusions requiring attribution until the coverage checks pass. EI-06 supplies the labor component of EI-05.

### 3.11 System-of-record configuration

Use the [approved enterprise mapping in overview section 5.5](agentic-engineering-insights-overview.md#55-recommended-systems-of-record-for-a-typical-enterprise) as the onboarding default. Store the customer's actual choices as versioned configuration. The following fields describe the proposed authority configuration; they are not additional required fields on every raw event.

| Configuration field | Purpose |
|---|---|
| `authority_mapping_id`, `mapping_version`, `valid_from`, `valid_to` | Stable identity and effective history of the ownership decision |
| `tenant_id`, `project_id`, `entity_type`, `source_namespace` | Scope of the decision, including provider instance, repository or catalog namespace where relevant |
| `authoritative_source_connection_id`, `native_id_field` | Registered connection that owns the ID and the source field that carries it |
| `business_owner`, `technical_owner` | Accountable business function and connector/data steward, recorded as approved role or team references |
| `authoritative_fields`, `relationship_authorities` | Which attributes and relationships the system controls; ID ownership does not imply ownership of every associated fact |
| `conflict_resolution_rule`, `exception_owner` | Precedence and review responsibility for conflicting values, stale copies or ambiguous mappings |
| `alias_mapping_ref`, `migration_rule` | Retain renamed keys and mappings during source-system migrations without silently merging unrelated records |

#### Ownership and conflict rules

- **One authority per scoped ID type:** require a single effective authority for the same entity/namespace and interval. Multi-tool enterprises can register separate namespaces. Do not choose a winner merely because its event arrived most recently.
- **Work ownership:** the selected tracker owns Epic/Story identity and dated backlog relationships. Branch names, commit trailers and PR fields carry references. Preserve discrepancies and route unresolved conflicts to the configured owner.
- **Investment and financial ownership:** the investment approval system owns its Business Case ID and approval state. The AI Business Case Registry retains that reference and owns the registered AI baselines and targets. Finance ERP owns funding/WBS references and posted actuals. The Budget Controller owns reconciled delivery-cost attribution derived from usage, invoices and approved allocation rules, with provenance to each source.
- **Execution ownership:** the session/run platform owns the source execution ID and runtime state; the gateway owns its call ID. Keep provider request IDs and normalized Insights record IDs distinct. The mapping connects them without turning a planning sub-task into an execution run.
- **Release and deployment ownership:** the designated release registry owns release identity and manifest. The deployment system owns the executed deployment ID and result. Approval/change records link to deployments; approval alone does not establish that production changed.
- **Incident and test ownership:** resolve alerts to the designated incident record and managed test cases to versioned executable tests. Preserve each native identity, attempt and retry. Similar titles or a common short test name are insufficient to merge records.
- **Scope and source availability:** ADP tenant authority and the Insights control plane retain ownership of authorization scope. A copied product, project or tenant ID cannot grant access. If the authoritative source is unavailable, retain the latest known version with freshness status and withhold conclusions requiring a fresh value; do not silently promote a downstream copy to authority.

---

## 4. Relationships

| From | To | Cardinality | Stored as | Changes over time? |
|---|---|---|---|---|
| Product | Initiative | n → n | Scoped relationship records | Yes, with valid-from / valid-to dates |
| Product | Epic | n → n | Explicit product attribution links, including epics with no initiative | Yes, with dates |
| Product | Story | n → n | Explicit attribution exceptions to the epic mapping, with precedence recorded | Yes, with dates |
| Initiative | Epic | n → n | Delivery-grouping links; no link required when initiative is not applicable | Yes, with dates |
| Business Case | Initiative | n → n | Funding/target links from the Registry | Yes, with dates and allocation policy |
| Business Case | Epic | n → n | Direct funding/target links; retain provenance separately from inherited links | Yes, with dates and allocation policy |
| Epic | Story | 1 → n | link table | Yes, with dates (stories move) |
| Story | Task | 1 → n | `story_id` on Task | No |
| Task | Call record | 1 → n | `task_id` on Call | No |
| Task | Commit | n → n | Provenance links from trailers and PR/platform metadata; preserve mixed contributions | Corrections appended |
| Commit | PR | n → n | Provider-qualified commit/PR links, including squash or cherry-pick provenance where available | Corrections appended |
| Story | Release | n → n | calculated from commits in the release | No, once released |
| Release | Deployment | 1 → n | `release_id` on Deployment | No |
| Deployment | Incident | 1 → n | `caused_by_deployment_id` | Set during the incident review |
| Story | Scenario | n → n | tags | Yes (regression scenarios added later) |
| Scenario | Test | n → n | versioned annotation/mapping | Yes |
| Test | Test Run | 1 → n | `test_id` on Test Run | No |
| Commit | Test Run, Coverage, Scan finding | 1 → n | `commit_sha` | No |

### 4.1 Business-context links and rollups

Each product, initiative or funding link carries `relationship_id`, qualified `from_ref` and `to_ref`, `relationship_type`, `valid_from`, `valid_to`, source provenance and `mapping_version`. Corrections append a superseding version. Any cost allocation also records its policy version and allocation basis.

- **Product attribution:** resolve each epic's explicit product links, then its stories using dated Epic → Story membership. Initiative membership supplies delivery context; membership in an initiative spanning several products does not automatically attribute every story to every product. Record approved story-level exceptions as explicit scoped Product → Story links with the same dated fields.
- **Optional initiative:** `not_applicable` is valid for routine work. Reserve `unknown` for an expected but unresolved mapping. Missing optional context must not quarantine otherwise valid execution evidence.
- **Funding:** resolve direct epic funding and funding inherited through an initiative, retaining both paths. Deduplicate a case reached through several paths. A business-case relationship alone does not authorize charging the full cost to every case.
- **Aggregation:** deduplicate facts by their canonical identities before computing metrics. Allocate shared cost and human effort once under an approved policy, with any unallocated remainder visible. Product/initiative views can overlap; label this and do not sum their counts, rates or benefits. For additive portfolio counts, choose a single primary product/initiative attribution for each story and retain secondary associations for filtering. Keep the overview's six metric definitions and denominators.
- **History and access:** resolve context using the event's effective date and retain the mapping version. Publish restated history explicitly when mappings are corrected. Cross-project reporting checks access to every contributing Insights project; business links cannot widen access.

---

## 5. How each ID gets attached, by stage

| ID | Stage 1: Story level (desktop) | Stage 2: Epic level (cloud agents) | Stage 3: Release level |
|---|---|---|---|
| Product / Initiative IDs | Resolve product catalog and dated tracker mappings; initiative can be not applicable | Carry the validated context into dispatch with its mapping version | Resolve release stories to their dated product/initiative links; a release can span products |
| Story ID | Branch name (`PROJ-123-…`), enforced by a branch rule and PR template | The story starts the agent run, so it's always present | Inherited from commits |
| Task ID | Gateway generates one per session | ADP Task API generates one per agent run | Nightly runs get one per run |
| Session / run ID → commit | Coding tool adds a trailer | Platform adds it automatically | Platform adds it automatically |
| Epic ID | From the tracker link | From the tracker link; the planner agent creates stories under the epic | Unchanged |
| Release ID | Designated release registry or governed repository release record | Same authority; included in the manifest | Pipeline propagates the release identity at promotion and records a separate Deployment ID |
| Scenario / Test ID | Developers tag tests | Agents are asked to tag tests from acceptance criteria | Regression suites tagged |
| Typical link rate (illustrative) | 85% → 95% | ~99% | ~100% |

### 5.1 Where each ID is minted in ADP

The [project-registry identity chain (#5411 §11)](https://github.com/aws-e/adp/issues/5411)
is the authority for the ADP-specific attachment rules below. The existing
IDs listed here are not evidence that the proposed registry or Insights join
is deployed.

| ID | Minting authority | Current versus target attachment |
|---|---|---|
| `project_id` | Project registry (#5411); never minted by Insights or derived from a repository name | **Target (EI-S03):** bind each delivery flow to one registered project and inherit it on emitted records (EI-S04) |
| `product_id`, optional `initiative_id`, `business_case_id` | Product catalog or registry; tracker/PMO or registry; business-case registry, respectively (#5411 §11) | **Target (#5411):** dated product, initiative and funding links resolved at event time; `not_applicable` is valid for an unused initiative |
| `epic_id`, `story_id` | Work tracker (source-native IDs) | **Current:** tracker issues and links exist. **Target (EI-S02):** typed node lineage carries `story_id` rather than relying on issue-body comments; retain qualified tracker identity |
| `flow_id`, node ID; `task_id` | Delivery engine; gateway Task API (or gateway desktop session), respectively | **Current:** engine and gateway mint these IDs. **Target (EI-S03, EI-S04):** carry the registered project and story through flow, node, task and emission |
| `call_id`; commit/PR IDs | Gateway usage ledger; source-control provider, respectively | **Current:** each owner records its native ID. **Target (EI-S04):** join the call and accepted commit/PR to the task with qualified source and project context |
| `release_id`, `deployment_id` | Designated release registry; deployment receipt producer | **Current:** engine-dispatched deployments have receipts. **Target (#5411, EI-S04):** bind release and deployment evidence to the project and shipped stories |

---

## 6. Data checks

### 6.1 On arrival (each event)
- **Required fields present:** required scope, source and entity keys for that record type, plus its required relationship keys. Quarantine missing required evidence with a reason. Optional initiative membership is not a required event key; unresolved product attribution is a visible context gap and does not erase valid raw evidence.
- **No duplicates:** deduplicate within tenant, project and source connection using the immutable source event identity. If one event yields several records, include record type and source-native entity ID. Preserve revisions and retries as distinct evidence.
- **Known IDs:** the parent must exist in the registry, for example a Task's story must exist in the tracker copy. If not, the event is held and retried after the next tracker sync.
- **Authoritative source:** resolve the scoped ID through the effective authority mapping in section 3.11. Preserve source-native identity and conflicting references; quarantine ambiguous joins without treating a downstream copy as the owner.
- **Sensible values:** no negative cost, no end before start, timestamps not in the future.

### 6.2 Daily
- **Orphan and context checks:** Tasks with no Story, Stories with no Epic, epics without product attribution, and investment work with no direct or inherited Business Case. Distinguish a deliberately omitted initiative from an unresolved expected link. Show product, initiative and funding coverage separately from the story-linked rate.
- **Cost check:** reconcile AWS cost against the relevant AWS bill and non-AWS subscriptions against their own invoices. Include shared allocations once and disclose unlinked spend.
- **Deployment check:** deployments recorded vs the pipeline's own history.
- **Status check:** merged PRs vs story status in the tracker.
- **Freshness:** time since the latest successful source sync or heartbeat, with billing lag disclosed separately. A quiet source is not automatically stale.

### 6.3 Data trust panel (shown next to every number)

| Check | Definition | Threshold (example) |
|---|---|---|
| Linked | Events with a valid Story ID ÷ all events | ≥ 95% |
| Business context | Share of eligible work with resolved product attribution, expected initiative context and funding links, reported separately | Agree coverage before product/initiative ROI verdicts; omit not-applicable initiatives from the expected-link denominator |
| Spend captured | Reconciled ledger cost ÷ independently billed cost for the same scope and period; check AWS and non-AWS separately | ≥ 98%, with variance explained |
| Tests reported | Merged PRs with test runs attached ÷ merged PRs | ≥ 95% |
| Orphans | Tasks or Stories without a parent | ≤ 2% |
| Human effort covered | Share of in-scope activity represented by the approved estimate, checked against a calibration sample | Coverage and uncertainty approved before a cost/capacity verdict |
| Fresh | Time since the latest successful source sync or heartbeat, excluding disclosed billing lag | < 1 hour for operational sources |

**Rule:** follow the overview's [data-trust rules](agentic-engineering-insights-overview.md#64-layer-4-data-trust-shown-next-to-every-number). Apply each check to the inputs the metric requires. Show **Provisional** estimates with coverage when evidence is incomplete, and withhold firm success verdicts or autonomy promotion based on them. Show **Not enough data** when essential sources, denominators or complete observation windows are unavailable. Missing records never imply zero incidents or zero human effort.

---

## 7. Evidence for the six scorecard metrics

The overview's [section 6.1.1](agentic-engineering-insights-overview.md#611-exact-definitions-and-collection-methods) owns the exact formulas, eligible populations, reporting windows and allocation rules. This table defines which lineage records support each metric. Version the metric pack and rebuild comparisons from retained evidence when definitions change.

| Metric ID | Scorecard metric | Evidence path and measurement level |
|---|---|---|
| EI-01 | Lead time per story | Story → linked commits → release manifest → first successful production deployment completing the story; median over the eligible shipped-story cohort |
| EI-02 | Stories shipped per team per week | Story completion evidence plus dated team ownership; distinct first shipments divided by weeks in the team's reporting period |
| EI-03 | Change failure rate | Production deployments plus confirmed causal rollback, emergency-fix and incident links; distinct deployment denominator with a complete 7-day observation window |
| EI-04 | Rework rate | First-shipped story → corrective PR/revert or `fixes_story_id` record, with reason; distinct story denominator with a complete 30-day observation window |
| EI-05 | Total cost per story | Reconciled calls + non-call cost allocations + EI-06 effort × approved loaded rate; all in-scope team-period cost divided by distinct stories first shipped in that period |
| EI-06 | Human effort per shipped story | Approved effort estimates covering all delivery activities, calibrated and deduplicated; all in-scope team-period human hours divided by the same distinct first-shipped-story count |

Unfinished, abandoned and corrective work remains in the EI-05/EI-06 numerators. Directly attributed lifetime cost for one story is a supporting drill-down and need not equal the team-period unit cost. Record human, agent and mixed contributions without forcing mixed work into a binary category. Report team aggregates and restrict individual evidence under the organization's privacy and employee-representation requirements.

---

## 8. Storage on AWS

| Layer | What | Service |
|---|---|---|
| Raw files | JUnit XML, SARIF, coverage reports, webhook payloads | Amazon S3 (lifecycle to cheaper tiers; longer retention for payments code) |
| Evidence tables | One table per entity in section 3, append-only | Amazon S3 Tables (Apache Iceberg) with time travel |
| Live lookups | Scoped product/initiative/funding mappings, story → epic, task → story and ID registry for the linker; dated history retained in evidence tables | Amazon DynamoDB |
| Quarantine | Events that failed a check, with the reason | S3 Tables |
| Metrics | Versioned views for the six scorecard metrics and stage detail | Amazon Athena views, AWS Glue jobs |
| Access | Team-level by default; restricted individual and transcript access | AWS Lake Formation |
| Dashboards | Story, epic and release cards; data trust panel | Amazon Quick Sight |
| Transcripts | Agent prompts and outputs | Separate S3 bucket, tighter access; linked by `transcript_ref` |

---

## 9. Worked example: one story traced end to end (illustrative)

This example shows the record-level evidence for a single story. For the complete business-case approval, enterprise-system handoffs and pilot-team scorecard, see the overview's [checkout modernisation scenario](agentic-engineering-insights-overview.md#14-worked-scenario-business-case-to-roi-scorecard). The scope labels below are illustrative; a real deployment must preserve the same qualified project and source references throughout its own trace.

```
Scope: tenant-example / INS-PROJ-01 (Insights evidence project)

PRD-CHECKOUT Checkout
 └─ INIT-2026-014 Checkout modernisation
     funded by BC-2026-014 Checkout and payments
     └─ CHK-12 Checkout redesign
         └─ PROJ-123 Add saved cards            shipped in REL-2026.11.2
             ├─ TSK-01 human_session  (developer-01, 52 min)    $4.10   commits a1f…, b7c…
             ├─ TSK-02 cloud_agent    (agent run 9f2)     $7.80   commit c3d…
             │
             ├─ SCN-0041  store card on success
             │    └─ test_save_card ─ 6 runs, all pass on c3d…
             ├─ SCN-0042  reject expired card
             │    └─ test_expired_card ─ 8 runs, 1 flaky retry, pass on c3d…
             ├─ Coverage +3% · 0 new findings · review 4h (human)
             └─ REL-2026.11.2 → staging ✓ → canary ✓ → prod ✓ · no incident in 7 days

Lead time 2.1 days · linked AI call cost $11.90
```

All IDs and values above are fictional. The 52-minute session and four-hour review do not establish complete, non-overlapping human effort. Total delivery cost and EI-06 remain pending until planning, supervision, validation, shared-cost allocation and effort coverage are established. No incident in seven days is evidence for this deployment only when the incident source is complete. The 30-day rework result is still pending. A single story illustrates traceability; it is not the full team scorecard.

---

## 10. Open questions

1. **Task in Jira or not:** should desktop sessions appear as Jira sub-tasks, or only in our system? Recommendation: only in our system, so developers don't have to create sub-tasks.
2. **ADP fit:** confirm that ADP's Task API can carry `story_id` and return a run ID usable as `task_id`.
3. **Scenario tooling:** Gherkin tags, a test management tool, or test annotations only. Pick one per organization.
4. **Commit trailers:** they can be removed by squash merges. Fall back to PR-level metadata, and count trailer loss in the Linked check.
5. **Loaded rate:** agree one rate with finance for metric 5, and keep it fixed across stages so the comparison stays fair.
6. **Identifier and adapter contracts:** approve scoped key serialization, source-alias rules, run/job/test-attempt identities, required fields and correction semantics against the shared service design before implementation.
7. **Effort and allocation contracts:** define the estimation method, overlap removal, calibration, coverage and finance-approved allocation rules supporting EI-05 and EI-06. Use the overview's six metric definitions and evidence thresholds throughout.
8. **Product and initiative mappings:** select the authoritative catalog/tracker and mapping owners. Approve primary attribution, story-exception precedence, shared funding/cost allocation and the expected coverage for product/initiative verdicts before publishing portfolio totals.
9. **Systems of record:** confirm the section 3.11 authority configuration, business/technical owners and conflict rules for each customer's namespaces. The overview's vendor examples are recommended choices, not assertions about an existing customer deployment.

## Stage-1 repository task-board producer

At each checkpoint, the Codex controller writes `.adp/tasks/<issue>.json` on
the story branch. Version-2 entries contain `started_at`, `finished_at`,
`run_id`, `attempt`, and a credential-masked `checkpoint_note` limited to 400
characters; `pattern_id` is optional. The header keeps `updated_at` and holds
the dispatch `flow_id` and graph `node_address` when available. Null timestamps
mean not started or not finished; null lineage means metadata was unavailable;
zero attempts mean no observed attempt. The reviewer reads these fields
without changing the existing UI read model. Version-1 boards remain readable
with absent fields defaulted in memory and no file rewrite. This repository
history is evidence for later ingestion, not a replacement for the platform's
execution-run identity or a deployed Insights service.
