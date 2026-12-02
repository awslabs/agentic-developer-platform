# Engineering Insights: source records, capture and view lineage

**Status:** product/design proposal, 2026-11-17; code reviewed at
`768d7adc6203c6e9228448114c12a72d3b73d0c4`. Start with
[the user views and metric definitions](views-and-metrics.md). This catalogue
specifies the evidence each view needs, including existing foundations and
unimplemented integrations. It does not claim every listed event is already
emitted or collected.

## 1. Work back from the result

| View / metric | Required capture families | Essential relationship | Without it |
|---|---|---|---|
| DORA deployment frequency | C10 deployments + C12 service/environment mapping | Observed deployment → designated production service | Only build/deployment-attempt diagnostics are available |
| DORA change lead time | C02 code + C05 artifact/build + C10 deployment + C12 mapping | Commit → artifact contents → observed production deployment | PR cycle time or build time cannot replace it |
| DORA recovery, failure and deployment rework | C10 deployments + C11 incidents/restoration + C12 classification | Original change → confirmed intervention; corrective deployment → incident; failure → restoration | Unknown stability/recovery, even if every CI run succeeded |
| Flow/velocity and predictability | C01 backlog + C12 workflow/team mapping; C02/C03/C05/C09 for bottlenecks | Native work identity → dated transitions/commitment → explicit waits/completion | A current issue status supplies inventory, not historical cycle time |
| Requirements/test quality | C01 requirements + C06 catalog/selection/results + C09 assessments | Criterion revision → scenario/test revision → intended instance → result/assessment | Reported tests alone cannot establish requirements coverage or acceptance |
| Code coverage | C02 code revision/diff + C05 build + C07 coverage | Tested tree and base/head diff → report/instrumented source population | A percentage without scope/revision cannot explain changed-code quality |
| Security/release readiness | C08 scans/findings + C09 gate inventory/decisions + C05/C10 candidate + C12 policy | Exact candidate → required checks → evidence → current decision | A list of passing checks cannot prove all required gates ran |
| Direct costs and agent operations | C03 work/runs + C04 usage/ledger + C12 attribution; C09 for independent acceptance | Logical task → every run attempt → usage/charge → delivered/accepted outcome | Spend can be reported at its known scope, but not invented per-story attribution |
| Full cost per shipped story | Qualified shipped-story data from C01/C02/C09/C10 + C04 costs + C13 effort + C12 allocation | Team-period numerator → eligible shipped-story denominator; direct work links retained separately | AI/platform cost remains useful, but full delivery unit cost is unavailable |
| Reliability and experience | C11 monitoring/incidents + C12 SLO; C13 team feedback, with C02/C05/C09 feedback timings | Versioned SLI window → eligible/good events; team feedback → stated response population | Incident counts do not establish uptime; activity counts do not establish satisfaction |

Capture only the selected Product's authorized sources and data needed for its
enabled views. A connector being available is not a reason to copy every object
from that system. One source record may support several views without being
charged or counted several times in one aggregate.

## 2. Capture methods and source ownership

- **Tool records:** reuse ADP's registered native connections and the pinned
  DevLake collectors/tool models/domain converters where the required slice is
  supported. The Go worker receives scoped access through ADP's broker; it does
  not require another GitLab/GitHub credential for an existing native connection.
- **Provider changes:** future verified webhooks can prompt a bounded source
  refresh. Reconcile using the provider's history/API and cursors to cover missed,
  duplicated and out-of-order deliveries. Webhook delivery is not exactly-once
  processing and does not itself establish the authoritative current object.
- **ADP execution and control records:** consume governed, versioned exports
  from their owning services. Insights does not run analytical queries against
  live Gateway/engine tables. Repository task boards are captured at an exact
  revision and reconciled with the owning execution record.
- **Reports:** CI/harnesses publish manifests and reports through authenticated,
  bounded evidence handoffs. Retain raw report references/checksums and parse to
  the appropriate versioned records. Existing diagnostic uploads alone are not
  generic Insights admission or qualification authority.
- **Registry and finance:** consume dated source-owned mappings and ledger
  revisions. Retain provenance and allocation policy; do not infer them from a
  repository name, current team membership or a source's business project key.
- **Human inputs:** collect only explicitly provided classifications, decisions,
  approved effort estimates and optional team feedback. They have an accountable
  source and effective time, rather than being inferred from chat or presence.

**First release:** collection is on demand, for the selected GitLab/Jenkins pair,
with the existing two-provider, 30-day and five-page-per-source bounds. Automatic
job pickup/publication is delivery work. Scheduled collection, webhook-triggered
refresh, broader history and report adapters are later capabilities with their
own limits. A page cap preventing complete traversal fails the refresh without
advancing its checkpoint; it must not publish a supposedly complete dataset.

For each enabled feed, record the requested window, history actually available,
last attempted/successful sync, cursor, capture limit, deleted-object visibility,
lag and error. Do not invent past transitions from today's snapshot. When a
provider lacks history, begin prospective capture and disclose the history start.
Retention/backfill must cover the selected metric's observation window; the
first release's limits are not automatically sufficient for every mature cohort.

## 3. Capture catalogue

The names below describe **logical source changes and snapshots**. They are not
claims of new webhook names or implemented JSON schemas. Existing v1/v2 schema
names retain their current meaning; new domains need explicit versioned adapter
contracts before ingestion.

### C01 — Backlog, requirements and commitments

**Sources:** the Product's designated Jira, GitHub Issues/Projects, GitLab or
Linear tracker. Use one designated work authority and explicit cross-source
aliases rather than counting mirrored issues twice.

**Capture:** creation; brief/criterion edits; state transitions; reopening,
blocking and cancellation; parent/dependency changes; sprint/cycle membership;
commitment baseline and later scope changes; work type, estimates and dated team
assignment; deletion/tombstone when supported.

**Minimum evidence:** stable native work ID plus display-key history; source
revision; observed and effective timestamps; original and mapped state; old/new
state or authoritative changelog; work type/size/risk where governed; parent and
dependency references; sprint identity/boundaries and original/changed estimate;
brief/active criterion IDs and revisions; source URL. Text snapshots remain
restricted source evidence; use the same stable criterion keys on later edits.

**Capture path:** registered tracker API/history plus verified change hints;
versioned requirements snapshots independent of test runs. Reuse the checked-in
`story_revision` and `acceptance_criterion` contracts for new requirements work.

**Views:** FLOW-01…06, QUAL-01/02, AGENT work funnel and shipped-story/cost
denominators. Tracker Done is workflow completion; production shipment requires
deployment and acceptance evidence. Missing criteria/history remain visible gaps.

### C02 — Code repositories, changes and reviews

**Sources:** selected GitHub/GitLab repositories through existing native
connections; provider APIs/webhooks under the configured scope.

**Capture:** commit observation; PR/MR creation, draft/ready transitions, updates,
review requested/submitted/dismissed, merge/close/reopen; revert or explicit
corrective-change linkage; tag/release observation when used by release authority.

**Minimum evidence:** stable repository ID; commit and parent SHAs; authored and
committed times separately; PR/MR native ID, base/head/merge SHA; lifecycle and
review timestamps; review ID/decision/actor class; authoritative work/task links;
file/diff counts and base revision for coverage; source-native link. Preserve
automation/human/mixed/unknown provenance where evidenced, not inferred from a
bot-looking name.

**Views:** DORA-02, FLOW-06, stage bottlenecks, changed-code quality, work→code
lineage and story rework. Branch names or message mentions are candidate links;
resolve and validate them within configured source authority. Preserve squash,
cherry-pick and merge provenance; matching a short SHA across repos is insufficient.

### C03 — Agent tasks, runs, attempts and waits

**Sources:** ADP's task boards, orchestration/run records and governed execution
exports; external agent platforms only through an admitted adapter.

**Capture:** work admission; queue/start; task-board revision/progress; explicit
wait entered/left; review/repair handoff; retry/resume; terminal completion,
failure, cancellation or limit stop; human steer/pause/abort where observed.

**Minimum evidence:** logical task/work reference; native run and attempt ID;
parent/resume/repair relationship; requested and actual executor/model/tool
versions where recorded; pinned source/requirements/plan revision; state/times;
typed failure or wait reason; blocked dependency and accountable next action;
output PR/artifact references; independent acceptance reference; usage linkage.
Capture durations only for observed intervals, retaining unknown/overlapping
intervals. A run's completion result and a reviewer's acceptance are separate.

**Capture path:** bounded source-owned event/revision export. Task-board claims
are reconciled with execution and delivery evidence. Structured metadata and
restricted output references are sufficient; raw prompts, transcripts, tool
payloads and hidden reasoning are not required for these metrics.

**Views:** AGENT-01…05, FLOW-04, COST-02. A retry is another attempt, not another
story completed. Agent/runtime activity cannot measure active human labor.

### C04 — Usage, cost, budgets and allocation

**Sources:** model usage metering, ADP Budget Controller/ledger, authorized cloud
billing and invoice/finance feeds for the agreed delivery scope.

**Capture:** usage/call completion; estimate and settled/reconciled charge;
correction/refund; budget-policy change; reservation acquired/released/settled;
limit/allow/stop decision; approved non-call cost allocation and its revision.

**Minimum evidence:** native call/provider request ID; logical run/attempt/task
links; model/serving path; input/output and cache token categories; amount,
currency, cost basis and effective period; price/reconciliation/allocation
revision; ledger/invoice reference; budget scope and reservation identity;
direct/unattributed/shared attribution and current accounting availability.

**Capture path:** read-only governed ledger/usage exports. Reconcile estimates
with authoritative charges without adding both as spend. Keep differently
denominated currencies separate unless a dated conversion policy is supplied.

**Views:** COST-01…04 and agent cost breakdowns. Include spend on unsuccessful,
cancelled and unfinished work. Do not estimate available budget from null
accounting or derive true delivery cost solely from token counts.

### C05 — CI pipelines, jobs, stages and artifacts

**Sources:** selected Jenkins jobs, GitLab CI pipelines and GitHub Actions runs
through qualified native connections. The Actions slice is read-only; it does
not ingest artifacts, logs, reports or deployment evidence.

**Capture:** trigger/queue/start; job and stage state changes; completion,
cancellation and retry; artifact publication; test/scan/coverage report inventory
and publication failures.

**Minimum evidence:** provider connection, pipeline definition/revision and
native run ID; run attempt; job/stage/matrix identity; trigger; requested and
actually tested source SHA; start/end/queue timestamps; normalized and original
status/result; failure category; artifact digest and source-content manifest;
report references/checksums; environment label as source metadata until mapped.

**Capture path:** DevLake collector → raw/tool/domain converter for supported
records, retaining native provenance; source-owned artifact/report handoffs for
additional evidence. Pipeline, job and attempt are distinct counting grains.
For GitHub Actions, the broker resolves the selected numeric repository against
the current App installation, then bounds run, attempt and job reads. The pinned
DevLake run/job converters supply native domain rows; the sealed source snapshot
keeps each `(connection, repository, run ID, attempt)` and its jobs even where
the converter has no job domain row (for example, a skipped job). The v1
`github-actions-v1` mapping publishes an attempt-qualified pipeline identity,
normalized status/result and unchanged original GitHub state; the Product view
links to the corresponding run attempt. A budget, permission, authority or
publication failure cannot assert complete coverage. This history does not
establish production deployment, report/test detail or DORA outcomes.

**Views:** first-release pipeline history, FLOW bottlenecks, test/security
drill-down and the artifact bridge for DORA-02. A pipeline with a deployment
stage still needs C10 observed production evidence. Two tools observing a
pipeline/artifact are not automatically two production deployments.

### C06 — Test catalog, intended selection and all result attempts

**Sources:** versioned consumer test/scenario catalog, test management where
configured, and framework reports from CI or an authorized test harness.

**Capture:** test/scenario definition and criterion-mapping revisions; intended
selection before execution and explicit amendments; pack/run admission and
completion; every parameterized instance and result attempt; missing-report
reconciliation; correction of previously reported results.

**Minimum evidence:** pinned requirements/catalog/selection snapshots; full test
identity, suite/job/matrix/parameter digest; layer (unit/integration/E2E/manual);
code/environment revision; run/instance/attempt IDs; passed/failed/error/skipped/
blocked/cancelled outcome; observed timings; failure category; raw report
reference/version/hash. Sensitive parameters are omitted, not hashed as a way
to retain secrets. Record whether the intended population is known.

**Capture path:** authenticated artifact publication and versioned parsing into
existing v2 `test_definition`, `coverage_definition`, `coverage_mapping`,
`test_run`, `run_test` and `test_result`. Preserve the source and parser version.
JUnit-like reports can provide results but usually do not supply an independent
complete intended-selection or requirements denominator; capture those separately.

**Views:** QUAL-01…03/05 and quality gates. A job summary is not a list of test
cases. Keep initial failure and later pass, and show unreported required tests.
Acceptance remains C09. v1 historical test attempts require the documented
compatibility mapping rather than being counted as v2 pack runs.

### C07 — Code coverage and changed-code coverage

**Sources:** coverage tools publishing LCOV, Cobertura, JaCoCo or equivalent
reports; SonarQube's supported analysis/measure interfaces where qualified.

**Capture:** analysis/report publication and correction; scope/filter or
instrumentation changes; base/head comparison linked to the actual tested tree.

**Minimum evidence:** analysis/build/run ID; repository and tested revision;
base/head/diff revision; tool/version and exclusions; covered/coverable line and
branch counts, per-file mapping, changed-line population; report hash/reference.
Retain unsupported counters as unknown rather than forcing them to zero.

**Views:** QUAL-04, changed-code review and coverage gates. Aggregate counts for
compatible scope, not averages of percentages. If the base/head mapping or
required file reports are missing, changed-code coverage remains unavailable.
Sonar discovery or issue collection does not prove its coverage feed is captured.

### C08 — Security, dependency and code-analysis findings

**Sources:** SonarQube analysis where relevant; configured SAST, dependency/SCA,
secret, container, IaC and license checks; ADP/L5 security outputs with explicit
source/run contracts. A provider's availability does not enable every scanner.

**Capture:** scan requested/started/completed/failed; findings opened, observed,
resolved or reopened; severity/rule changes; documented suppression or accepted
risk. Keep finding lifecycle separate from scan execution and gate decisions.

**Minimum evidence:** native scan ID and attempt; scanner/rule/database version;
scanned repository/commit/artifact/environment and scope; completion/coverage;
native finding ID or versioned fingerprint; rule/category/severity and relevant
location/package; first/last observed timestamps; fix reference and resolution
reason; restricted raw report URI/hash. A SARIF adapter can retain standardized
finding evidence; SBOM/provenance inputs require their own declared schema.

**Views:** SEC-01/02 and quality trends. Count repeated observations as the same
finding under the matching policy; do not merge unrelated scanners' findings
without an explicit equivalence rule. No findings from a failed/missing scan is
unknown coverage. Do not store discovered secret values in analytical records.

### C09 — Required gates, assessments, approvals and exceptions

**Sources:** repository rules/checks/reviews; CI quality/security gates; ADP
evaluations, budget/access/release control decisions; authorized human or policy
assessments. Select the designated authority per gate type.

**Capture:** required gate-set/policy revision for a subject; request/queue/start;
each evaluation attempt/result; human/policy decision; dismissal/revocation;
waiver request/grant/expiry; invalidation when subject or policy changes.

**Minimum evidence:** gate identity/type (review, test, coverage, security,
architecture, budget, deployment readiness, release acceptance, etc.);
required/conditional/not-applicable policy and revision; exact subject
PR/commit/image/deployment or criterion revision; attempt; outcome and evidence
references; requested/evaluated/decided timestamps; assessor authority;
rationale; waiver scope/owner/expiry; actionable blocking reason.

**Capture path:** source-owned decision/receipt exports plus authoritative
required-gate configuration. Reuse v2 `acceptance_assessment` for criterion
assessments. Generic release/control gate history requires an explicit adapter
contract; do not stuff it into test-result schemas or treat imported text as
permission to act.

**Views:** QUAL-02, SEC-02…04, FLOW wait time and AGENT completion/intervention.
Preserve technical outcome, policy decision and release eligibility separately.
An Insights view reports the decision; it does not approve a gate itself.

### C10 — Releases, deployment attempts and observed production state

**Sources:** the designated delivery controller, such as Argo CD, a release
pipeline or ADP's authenticated deployment receipts, plus observed rollout/health
evidence. Release registry/planned scope is a separate input.

**Capture:** release plan/revision; deployment requested/started; rollout and
promotion; observed success/failure/cancellation; rollback and corrective
deployment; validated deployed artifact inventory. Preserve desired and observed
state separately.

**Minimum evidence:** source-native deployment/attempt ID; service and registered
environment; production classification and mapping version; release/rollout
grouping; application artifact digest and contained commits; GitOps/config
revision separately; operation/observed completion time; health verification;
result; parent/rollback/correction links; qualifying gate receipts and source URL.

**Views:** DORA-01…05, release readiness, shipped-story and rework cohorts.
Argo Synced alone does not establish healthy production delivery. An image tag
alone does not pin its contents. A planned release containing a story does not
prove that all accepted changes for the story reached production. If several
systems report the same rollout, preserve observations but count the configured
canonical deployment once; different real attempts remain distinct.

### C11 — Incidents, interventions, restoration and SLO measurements

**Sources:** PagerDuty or another registered incident authority; service
monitoring/APM such as CloudWatch or Prometheus; authorized post-incident
classification and recovery evidence. Monitoring adapters are additional work.

**Capture:** impact/detection/acknowledgment; incident updates; confirmed
restoration; closure/reopening; causal attribution; rollback/hotfix intervention;
unplanned corrective-deployment classification; windowed SLI measurements.

**Minimum evidence:** incident ID, service, severity and impact window; distinct
opened/acknowledged/restored/resolved times with observation source; causally
linked original deployment and supporting authority; corrective deployment IDs
and reason; recovery verification; SLI numerator/denominator, window, source and
definition revision. Keep open or disputed links visible.

**Views:** DORA-03…05 and REL. Incident close time is not automatically restored
service time. Unrelated incidents near a deployment are not attributed failures.
An unplanned corrective deployment can count as rework even when it succeeds.
PagerDuty's pinned DevLake plugin maps incident records into ticket types;
retain their incident identity/role rather than counting them as backlog stories.

### C12 — Product, service, team, environment and measurement policy

**Sources:** ADP Profile/Project and service registry; Context's dated business
relationships; authorized workflow, release, SLO and cost-policy configuration.

**Capture:** Product/Project/source binding creation, revision and retirement;
service/repository/environment mapping; dated team membership/ownership;
workflow Started/Finished policy; production classification; rollout grouping;
measurement/observation/attribution policy changes; relevant grant invalidations.

**Minimum evidence:** canonical registered IDs, relationship identity/revision,
valid-from/to and recorded-at timestamps, owner, policy version and mapping
status. Source business project IDs remain source attributes rather than
replacing ADP's Project access boundary. Do not include credentials.

**Views:** all. Resolve historical reporting context at effective time and
current access at read time. A Product spanning several Projects is not
authorization to read all of them. Current team names cannot rewrite historical
metrics. Missing optional initiative context must not block basic delivery views.

### C13 — Optional human effort and developer experience

**Sources:** explicitly approved work-session/activity sampling and loaded-rate
policy; voluntary team surveys/feedback; measured CI/review feedback intervals
from the other families.

**Capture:** approved effort estimates and corrections by activity category;
overlap removal/allocation; dated team-feedback responses and survey versions.

**Minimum evidence:** activity or sampled period, estimated active minutes,
restricted actor/team reference, method/version, uncertainty and coverage; cost
rate/currency where permitted; survey question/scale/window and eligible/responding
population. Publish team aggregates with agreed access/aggregation safeguards.

**Views:** EI-06, full COST-03 labor component and DX. Elapsed agent execution,
PR-open time, Slack messages or keyboard activity are not substitutes for a
credible effort or experience measure. This optional feed does not block the
initial operational, DORA or AI-spend views.

**Slack:** a selected channel may provide an explicit incident/work reference
when that reference is confirmed by the owning source. No headline view here
requires copying conversations. The pinned plugin's message data remains
tool-layer data; message count is not a productivity or effort metric.

## 4. Common identity, versioning and joining rules

Every admitted record needs source-native entity identity and revision/event
identity, current authorized tenant/Project/source context, schema/adapter
version and provenance. Retain source event/effective time separately from
ingestion time and source read time; absent timestamps remain absent. The
existing [lineage envelope and references](../../docs/engineering-insights/lineage-schema.md#30-standard-fields-on-every-record)
are the design authority. Extend schemas explicitly when a new domain needs it.

Canonical identity qualifies a native ID by tenant, Project, source connection
and entity type; collection adds its admitted cell context. Retain upstream
DevLake IDs and raw origins as provenance, not as tenant authorization. Native
event delivery IDs deduplicate redelivery; snapshot revision/digest distinguishes
an actual edit from the same observation read again. Store corrections and
deletions as new evidence with precedence; count the selected effective revision
instead of every historical copy. A deletion or missing page does not erase
history or justify assuming a finding is fixed.

| Link | Evidence that establishes it | Ambiguity behaviour |
|---|---|---|
| Work → task/run | Explicit dispatch/work reference with source scope and requirement revision | Keep unassigned execution visible; do not guess from a title |
| Work/task → PR/commit | Validated source reference/commit provenance; native repository identity | Retain candidate/unresolved link; exclude from metrics requiring confirmed attribution |
| Commit → build/artifact | Actually checked-out revision and artifact provenance/content manifest | Keep build diagnostics; no production lead-time calculation for an unproven artifact |
| Artifact → deployment/service | Observed deployed digest and registered service/environment mapping | Keep unclassified attempt visible; no assumed production count |
| Criterion → test → result | Exact requirement/catalog/selection versions and instance/attempt references | Coverage/acceptance remains unknown or inconclusive |
| Candidate → gate/assessment | Exact subject revision/digest, required policy and authorized decision evidence | Previous-subject decision stays historical, not current eligibility |
| Deployment → incident/recovery | Explicit causal/intervention/restoration references from the designated authority | Preserve unlinked/disputed incidents; no time-nearness inference |
| Work/run → charge | Call/run identity and dated allocation/reconciliation references | Keep spend in known-scope totals and show unattributed share |

ADP links and versions these records; it does not replace DevLake's engineering
domain model with a generic Fact object. Source raw/tool/domain data remains in
the isolated collection cell with IAM/TLS PostgreSQL access. Insights exports
validated evidence to versioned S3 snapshots/Parquet and serves bounded authorized
queries. Source-owned ADP records join through their own admitted contracts.
Access, source revocation, caches, exports and artifact retrieval retain current
Project boundaries. Caller-provided IDs, paths and source text do not grant access.

### 4.1 Reuse the existing ADP lineage structure

**Recommendation: use ADP's existing lineage contracts as the common structure
for these views, with DevLake retaining ownership of tool normalization.**
Several essential building blocks are already implemented or checked in. A
complete, populated cross-system lineage feed still needs integration and live
qualification.

| Existing building block | What to reuse | What remains for these views |
|---|---|---|
| [Versioned record and artifact references](../../modules/insights/schemas/lineage/v2/references.schema.json) | Tenant, Project, source connection, record type, native ID and exact revision; artifact version/hash | Every source adapter must actually supply and resolve those references; a reference alone does not authorize access |
| [Product-to-Test lineage design](../../docs/product-context/product-to-test-lineage.md) | Product → optional Epic → Story → criterion → scenario → Test navigation and the explicit context-to-Story revision bridge | This is a proposed integration contract; implement its adapters and authorized queries. Products spanning Projects aggregate separately authorized Project views |
| [Task-board criteria](../../modules/gateway/src/tasks/board.py) and [node lineage](../../modules/gateway/src/orchestration/models.py) | Existing work/task/criterion identities and typed execution context | Export the observed revisions and bind them to actual run, code and acceptance evidence |
| [v1 task/code/deployment contracts](../../modules/insights/schemas/lineage/v1) | Existing producer meaning, work references and source envelope | Preserve v1 compatibility. Its deployment schema does not contain the full artifact, production-observation and incident evidence required for DORA |
| [v2 requirements/test contracts](../../modules/insights/schemas/lineage/v2) and [evidence-chain helpers](../../modules/insights/poc/devlake/evidence_chain.py) | Exact criterion → scenario/test → planned instance → result attempt → assessment references and validation rules | Durable source capture, authenticated admission, reference resolution, publication and served views; offline helper success is not live feed acceptance |
| [DevLake observations](../../modules/insights/poc/devlake/cmd/collector-worker/internal/collection/observation.go) | The same six-field qualified references, native/normalized hashes, source batch, binding generation and resolved relationship evidence | Qualify each selected source slice and add explicitly evidenced cross-system links. Observations are marked `observation_only`, not accepted requirements |
| [Registry/context adapter](../../modules/insights/emitter/README.md) | Versioned change/revision readback and grant-aware replay/quarantine patterns | Bind authenticated publishers and a durable sink; some catalog history/provenance remains unavailable. The general emitter is not a completed runtime |

For example, an existing story/criterion reference can link to the ADP task and
its attempts, a GitLab commit, Jenkins test instances and an acceptance record.
The deployed artifact and incident edges extend that same structure when their
sources supply authoritative evidence. Preserve missing edges as gaps rather
than inferring them from matching labels or timestamps.

Source-specific payloads stay in their native/domain contracts. Costs, scan
findings and generic gate/incident history need their own versioned adapters
where existing schemas do not cover them; they must not masquerade as v2 test
results. Likewise, current v1 tasks require a story reference: standalone
execution needs an explicit compatible extension, not a fabricated story.

This gives implementation a concrete reuse boundary: existing identity,
versioning, source provenance, relationship and acceptance semantics; additional
capture and links only where a selected view needs them. It does not require a
replacement lineage model or make every view depend on complete story lineage.
For instance, deployment frequency can work from qualified service/deployment
records while story attribution remains incomplete.

## 5. Worked view-to-source example

This is illustrative, not a live result. For one selected Product/service:

1. The tracker supplies story `SHOP-42` revision 2 and its stable criteria (C01).
2. ADP records two attempts for the same task; the ledger reports USD 5.20 and
   USD 2.30 of reconciled AI usage (C03/C04).
3. A GitLab MR links the task/story to commit `C1`, committed at 10:00 UTC (C02).
4. Jenkins builds `C1` and publishes artifact `A1` plus independently pinned
   test-selection and report manifests (C05/C06).
5. One required test fails then passes on retry; coverage reports 80 covered
   lines out of 100 coverable lines for the stated scope (C06/C07).
6. Required test/security/review gates assess the exact candidate. A permitted
   assessor records the criterion-level verdict with its evidence (C08/C09).
7. The production controller observes healthy deployment `D1` containing `A1`
   at 12:00 UTC, under the registered service/environment mapping (C10/C12).

The corresponding views show a two-hour **change lead-time sample**, the actual
pipeline duration separately, a failed first test attempt and eventual pass,
80% line coverage for that report scope, the actual gate/acceptance states,
and USD 7.50 AI spend including both task attempts. They do not infer complete
human/total delivery cost, a shipped-story verdict for any other missing criteria,
or a zero change-failure rate without incident observation coverage.

## 6. What exists and what still needs delivery

| Area | Verified foundation at the reviewed revision | Remaining capture/view work |
|---|---|---|
| Profile connections/discovery | Focused SonarQube/Jenkins/Argo CD POC; managed GitLab native discovery reuse | Historical collection and analytics acceptance are separate |
| DevLake normalization | [Worker native tasks](../../modules/insights/poc/devlake/cmd/collector-worker/internal/worker/native_tasks.go) invoke upstream adapters for seven added providers; [native readback](../../modules/insights/poc/devlake/cmd/collector-worker/internal/worker/native_sql_readback.go) reads the selected domain slices | Qualify the required fields/source populations. Jenkins/GitLab pipeline conversion deliberately does not infer production/deployment classification |
| Managed GitLab collection | Native Profile binding exists; [grant admission](../../modules/gateway/src/products/connector_grants.py) still rejects that native source | Implement native grant/delegation/broker continuity without another vault token |
| Refresh execution | Existing job admission, leases/receipts and per-job worker execution | Automatic admitted-job pickup, publication and user-facing read path |
| Requirements/test evidence | Checked-in [v2 schemas](../../modules/insights/schemas/lineage/v2), mapping helpers and real CI report storage | Source capture/reconciliation, intended-plan admission, reference resolution and qualified dataset/views |
| ADP runs, costs and gates | Owning services record operational state, metering and receipts; task-board producers exist | Bounded, versioned exports and admitted view-specific joins; source records alone are not a complete Insights feed |
| Production/security evidence | ADP retains [authenticated deployment evidence](../../docs/adp-platform-deployment/deployment-evidence-s3.md) and [CI/security reports](../../docs/engineering-insights/ci-artifact-storage.md) | Selected-source adapters, required-gate/subject mapping, production/incident qualification and analytics |
| Product UI | Existing [Product Insights page](../../modules/gateway/frontend/src/pages/products/ProductInsights.tsx) exposes definitions/unavailable metric states and business-context evidence | Qualified datasets, view queries and source drill-down for the catalogue |

Some earlier POC prose predates the upstream converter wiring. Use the checked
implementation and exact source slice; neither importing a model nor listing a
provider establishes full historical capture. Broader security, incident,
monitoring, cost and gate schemas must not be described as implemented by the
existing v2 requirements/test schemas.

## 7. Acceptance for each new capture/view slice

Keep delivery bounded to a named user view. Its story owns:

1. A field/source mapping and known omissions, with fixture and authority owner.
2. Scoped collection through the real entry point and an independently retained
   provider oracle for the chosen window; data availability is checked separately
   from implementation.
3. Stable identity/revision/attempt handling, source-order corrections, restart
   and replay without inflation, and explicit incomplete/empty/deleted states.
4. Demonstrated joins and denial for foreign/colliding source IDs; query and
   artifact access are current, including revocation during processing.
5. A source→record→dataset→API→view comparison for the metric's exact numerator,
   denominator and reporting policy; missing evidence remains visible.

Reuse the isolated provider/worker tests, current publication patterns and
canonical contracts. Add the missing integration needed by the view; do not
build a new general event platform or reopen the old POC campaign to populate
this catalogue. The wider view roadmap and the first pipeline-history release
remain separate delivery scopes.
