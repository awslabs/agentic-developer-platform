# Engineering Insights: work back from the views

**Status:** product/design proposal, 2026-11-17. Source implementation reviewed
at `768d7adc6203c6e9228448114c12a72d3b73d0c4`. This defines the questions,
measurements and evidence we should support; implementation status is explicit
in [delivery coverage](#10-delivery-coverage). It does not add implementation stories
or expand the agreed first-release scope.

The Product overview should help a team answer four questions: **Are we
delivering faster? Is quality holding? What does delivery cost? What is stopping
the next release?** Users should be able to open a metric and inspect the work,
run or deployment behind it.

Design in this order:

```text
User question → view → precise metric → required evidence and joins
    → source capture → validated dataset → view with source drill-down
```

The [capture catalogue](data-capture-catalog.md) works back from the views below.
Its C01–C13 labels and the metric labels in this document are design references,
not new provider identities or implemented API types.

## 1. Standard frameworks and the Product views

There is no single standard dashboard covering all engineering outcomes. Use
established frameworks where they fit, and name ADP-specific measures explicitly.

| View | User question and resulting decision | Basis | Primary evidence |
|---|---|---|---|
| **Delivery performance** | How quickly and safely does this service reach production? Choose delivery improvements without trading away stability | DORA's current five metrics | Commits, deployed artifacts, production changes, incident/intervention links |
| **Flow and velocity** | How much work finishes, how long does it take, and where is it waiting? Adjust WIP, review capacity and commitments | Kanban flow metrics; optional team-local sprint planning | Backlog transitions, work classification, PR/review queues, CI and gate timestamps |
| **Quality and test evidence** | Is the intended behaviour tested, and are results trustworthy? Address missing tests, failing scenarios and unstable suites | Established test/coverage practice plus ADP's versioned requirements/test contracts | Criteria, scenarios, intended test selection, results/attempts, coverage reports, acceptance decisions |
| **Security and release readiness** | What blocks this exact candidate, and which exceptions are active? Fix findings or obtain a scoped decision | Source security policies, review rules and release gates | Scan runs/findings, required gate set, exact subject revisions, decisions and waiver expiry |
| **Costs and efficiency** | Where is money going and what completed delivery does it support? Adjust model/runtime choices and investment | FinOps unit-economics principles; ADP's existing cost definitions | Reconciled usage/cost, allocations, work/run attribution and shipped-story evidence |
| **Agent delivery operations** | Are agents completing useful work, retrying or waiting? Improve task scope, tools and operating limits | ADP operational measures; quality-paired comparisons | Task/run attempts, typed waits, limits, review findings, acceptance and cost |
| **Reliability** | Is the service meeting user expectations after release? Balance feature work and reliability | SRE SLIs, SLOs and error budgets | Monitoring measurements, SLO definitions, impact/restoration and incidents |
| **Developer experience** | Are feedback loops, collaboration and cognitive load improving? Identify friction that activity counts miss | SPACE's multidimensional perspective; optional team feedback | Voluntary team feedback and measured review/CI feedback loops |

Recommend Velocity, Quality, Cost and Readiness summaries on the Product landing
page, with these evidence views beneath them. Display DORA per application or
service; a Product with several services shows their breakdown before any
governed aggregate. Use team/service trends rather than individual rankings.
Avoid a composite productivity score that hides these different outcomes.

## 2. Delivery performance: current DORA definitions

The [official DORA guide](https://dora.dev/guides/dora-metrics/), last updated
2026-01-05 and checked 2026-11-17, defines **five** metrics. It groups change lead
time, deployment frequency and failed deployment recovery time under throughput;
change fail rate and deployment rework rate describe instability. Older
four-key dashboards need an explicit definition/version mapping.

| Metric | Measurement contract for ADP | Required source evidence | What must remain distinct |
|---|---|---|---|
| **DORA-01 Deployment frequency** | Distinct eligible production deployments per stated calendar period, with service, period and deployment count shown | C10 observed production deployment identity/time; C12 dated service/environment classification | CI builds, dry runs, staging deployments and repeated webhook deliveries are not production deployments |
| **DORA-02 Change lead time** | Elapsed time from a change committed to version control to its first successful production delivery for that service. Show distribution and sample size, e.g. median/p85, using the stated aggregation policy | C02 commit identity/time → C05 artifact contents → C10 successful production deployment and deployed digest | PR open-to-merge time, a GitOps manifest commit and whole-story lead time have separate meanings |
| **DORA-03 Failed deployment recovery time** | Elapsed time from the observed failure of a production deployment requiring intervention to confirmed service restoration. Show open/unrecovered cases alongside the completed-case distribution | C10 failed production change and recovery action; C11 impact/failure and verified restoration timestamps with causal linkage | General incident duration, a failed build and ticket closure time cannot stand in for deployment recovery |
| **DORA-04 Change fail rate** | 100 × distinct eligible production deployments requiring immediate intervention because of that deployment ÷ all eligible production deployments in the same qualified cohort | C10 production change population; C11 confirmed rollback/hotfix/intervention relationships and observation coverage | Count the original failed change once even if several incidents or repairs follow; do not infer causality from time proximity |
| **DORA-05 Deployment rework rate** | 100 × eligible deployments classified as unplanned work caused by a production incident ÷ all eligible production deployments in the stated period | C10 deployed changes; C11 incident/corrective-action relationship and unplanned-change classification | This counts corrective deployments, not failed original deployments or stories requiring later edits |

**Proposed counting policy:** identify actual production changes by the
designated delivery authority, including a change later rolled back. Deduplicate
transport retries and repeated observations of the same deployment. A new real
production attempt retains its own identity even if it uses the same commit.
Canary/promote/region events need an explicit service rollout grouping so neither
one rollout nor a failed sub-rollout disappears. Show the policy version. A CI
attempt that never changes production remains in CI diagnostics.

The DORA guide does not prescribe ADP's seven-day failure observation window.
Record the chosen observation/causal qualification policy, reporting cutoff and
unresolved classifications. Unknown incident coverage cannot produce a claimed
zero failure/rework rate. Open recoveries are censored observations, not zero
durations or invisible exclusions. Never silently average service percentages or
medians; recompute any valid aggregate from its underlying population.

**Illustrative distinction:** in a qualified period with ten deployments, two
original changes requiring intervention give a 20% change fail rate. If three
of the ten deployments are unplanned incident corrections, deployment rework
rate is 30%. Those two ratios answer different questions.

### Preserve the existing ADP outcome definitions

The [existing six-metric scorecard](../../docs/engineering-insights/agentic-engineering-insights-overview.md#611-exact-definitions-and-collection-methods)
remains authoritative for EI-01…EI-06. This proposal does not rename or overwrite
those measures:

| Existing measure | Relationship to the proposed views |
|---|---|
| EI-01 story lead time | Earliest linked commit to first production deployment completing the accepted story; different grain from DORA change lead time |
| EI-02 stories shipped/team/week | Production-completed eligible stories; different from CI runs or backlog items marked Done |
| EI-03 change failure rate | Existing seven-day mature-cohort policy; expose that policy when comparing with a DORA view |
| EI-04 story rework rate | Stories needing corrective work within 30 days; different denominator and window from deployment rework rate |
| EI-05 total cost/shipped story | Team-period delivery cost, including unfinished work and approved labor estimates, divided by eligible stories shipped in that period |
| EI-06 human effort/shipped story | Approved active-effort estimate, not agent runtime or elapsed review time; remains a separate disclosed estimate |

## 3. Flow and velocity

The [Kanban Guide, May 2025](https://kanbanguides.org/the-kanban-guide/2025.5/)
requires WIP, throughput, work-item age and cycle time. Pin the team's definition
of Started and Finished and retain historical state transitions; a current
backlog snapshot alone cannot reconstruct these measurements.

| Metric or view | Definition and grain | Inputs / drill-down |
|---|---|---|
| **FLOW-01 Throughput** | Distinct work items crossing the defined Finished boundary per week. Split planned features, improvements, defects and corrective work; define reopened-item treatment | C01 status/type/history; C12 workflow/team mapping → completed work list |
| **FLOW-02 Cycle time** | Finished time − Started time for eligible completed items. Show distribution and sample count | C01 historical transitions → item timeline |
| **FLOW-03 WIP and age** | Items started but not finished at the snapshot; age = snapshot time − start time. Include blocked and ageing items | C01 history → WIP/age table, cumulative-flow view |
| **FLOW-04 Waiting and bottlenecks** | Time in explicitly observed review, CI, dependency, approval and release waits; preserve unknown time and overlaps | C01/C02/C03/C05/C09 transitions → stage timeline and queue-age view |
| **FLOW-05 Predictability** | Completed original commitments / original committed items, plus added/removed scope shown separately. Completion uses the pinned sprint/workflow boundary | C01 sprint/cycle boundary, scope and estimate revisions → committed-vs-done and scope-change chart |
| **FLOW-06 PR review flow** | Time to first qualifying review, PR completion time, requested-review queue and review iterations | C02 PR/review events and role/automation classification → PR evidence |

If teams use story points, show **sprint velocity as a team-local planning
measure**: sum of eligible completed points under that team's estimation and
completion policy, with original/changed estimates visible. Do not use points
to compare team productivity. Throughput is the cross-tool starting point.
Forecasts require enough representative history and must show uncertainty;
neither a few pipeline runs nor count of commits establishes delivery capacity.

## 4. Quality, tests and requirements

| Metric or view | Definition | Inputs / drill-down |
|---|---|---|
| **QUAL-01 Requirements evidence coverage** | Active criterion revisions with valid scenario/test mappings / all active criteria in the pinned requirements snapshot. Show mapped, unmapped and unknown separately | C01 criteria + C06 versioned catalog/mappings → criterion/scenario/test matrix |
| **QUAL-02 Passing evidence and acceptance** | Show criteria with passing required evidence and criteria with a current authorized accepted assessment separately. A test pass does not itself accept a requirement | C06 selected instances/results + C09 assessment/policy → exact evidence and assessor |
| **QUAL-03 Test execution and retry health** | First-attempt and eventual outcomes per intended test instance. Report missing/not-run, failed/error, skipped/blocked and passed counts; execution completeness uses the authoritative selection denominator | C06 plan/results/attempts → suite, test, matrix and retry drill-down |
| **QUAL-04 Code coverage** | Covered / coverable lines and branches, plus changed-code coverage on the pinned base/head diff. Aggregate underlying counts for the same scope; do not average percentages | C07 reports, instrumentation/filter versions and C02 revision/diff → files and uncovered changed lines |
| **QUAL-05 Regression and flaky-test evidence** | Show introduced failures and observed retry recoveries. Classify flakiness only using a stated repeated-execution policy for equivalent code, test and environment | C06 retained attempts and environment/catalog revisions → failure history and classification evidence |

Requirements coverage, code coverage, test results and acceptance are different
views. Keep them visible separately. v2 `test_run` is a pack execution,
`run_test` is a planned instance and `test_result` is an attempt; v1 test-attempt
records must use the explicit compatibility mapping. Preserve failing retries.
Missing results cannot become passes, and later requirement edits cannot inherit
old acceptance automatically. Report tests observed without an intended plan as
unknown completeness, even if every reported test passed.

## 5. Security and release readiness

| Metric or view | Definition | Inputs / drill-down |
|---|---|---|
| **SEC-01 Findings and remediation** | New/open/resolved/reopened findings by category, severity and affected revision; age/time-to-fix under a documented fingerprint and scope policy | C08 scan and finding history → scanner/rule, artifact, fix and affected work |
| **SEC-02 Gate readiness** | Required gate set for this exact candidate, with each gate's passed/failed/pending/not-run/waived state, evidence age and policy revision | C09 requirements and decisions + C05/C10 candidate digest → blocking gate and accountable next action |
| **SEC-03 Gate quality and delay** | First-attempt pass rate by gate type on an explicit subject population; waiting time and decision latency shown separately from execution time | C09 attempts, request/evaluation/decision times → gate run and review |
| **SEC-04 Exceptions** | Active/expired/revoked waivers with subject, rationale, owner and expiry; show release eligibility under the applicable policy | C09 exception lifecycle → authorized decision and scope |

A clean scan requires an actual completed scan of the stated scope. No uploaded
findings is not a clean result. Disappearing findings are resolved only with
compatible scan coverage or explicit fix evidence. Keep a waiver labelled as a
waiver; it is not a passed security check. Readiness requires the **required**
gate inventory, not just the list of checks that happened to run. A gate accepted
for an old commit/image cannot accept a new candidate without an explicit policy.
These are engineering controls/evidence views, not an automatic compliance claim.

## 6. Costs and efficiency

Use the Budget Controller/reconciled ledger as monetary authority, consistent
with [FinOps unit-economics guidance](https://www.finops.org/framework/capabilities/unit-economics/).
Usage, estimates, budget caps, reservations and settled charges are distinct.

| Metric or view | Definition | Inputs / drill-down |
|---|---|---|
| **COST-01 Delivery spend** | In-scope spend by Product/Project, model/serving path and category; separate estimated, metered and reconciled amounts and currencies | C04 ledger + C12 dated attribution → usage/cost record and reconciliation |
| **COST-02 Cost by work/run/outcome** | Directly attributed lifetime costs for a story/task/run, with retries, failed/abandoned work and unattributed spend visible | C03 execution and C04 ledger → attempt/call and work link |
| **COST-03 Delivery unit cost** | EI-05 team-period total cost / distinct eligible stories first shipped in that period; AI-only unit cost is labelled separately | C04/C13 cost/effort + qualified C01/C02/C09/C10 shipped-story dataset → numerator and denominator cohorts |
| **COST-04 Budget and variance** | Cap, settled spend, active reservation and available balance as reported by their authoritative scope/period; planned-vs-actual with allocation policy | C04 budget changes/settlements + C12 scope → contributing runs and reservation lifecycle |

Keep spend on unfinished work in period totals. Attribute shared infrastructure
once; do not add an invoice and its already represented usage cost. A story's
lifetime direct cost is not the same as a team's period unit cost. Null budget
headroom is unknown, not zero or a measured unlimited balance. A zero delivery
denominator has no unit-cost value. Human labor needs approved estimation and
loaded rates; absent effort data permits an AI/platform-cost view, not a full
delivery-cost or cash-savings claim.

## 7. Agent delivery operations

These are proposed ADP measures, not DORA or a universal agent-productivity
standard. They should make failures and waits actionable.

| Metric or view | Definition | Inputs / drill-down |
|---|---|---|
| **AGENT-01 Work completion funnel** | Distinct admitted work → attempted → implementation delivered → independently accepted → shipped; keep these outcomes separate | C01/C03/C09/C10 → work, every attempt and acceptance |
| **AGENT-02 Retry and repair effort** | Attempts/repairs and spend per logical work item, preserving superseded/cancelled attempts and the failure class | C03/C04 → run timeline, reviewer finding and repair |
| **AGENT-03 Stalls and intervention** | Current wait duration and owner/action by dependency, permission, budget, reviewer, CI or infrastructure; human steer/pause/abort observed separately | C03/C09/C04 typed events → actionable stalled-work board |
| **AGENT-04 Time and cost by execution stage** | Observed active runtime and explicit waiting intervals plus cost, by task/risk class and agent/model/tool version | C03/C04/C12 → stage timeline and cost breakdown |
| **AGENT-05 Outcome comparisons** | Accepted/shipped results, first-pass quality, cost and mature rework for comparable human/agent/mixed cohorts | C01–C04/C06/C09–C12 → population, coverage and quality controls |

A successful process exit or merged PR is not a shipped/accepted story. A bot
account does not establish that an agent did all the work. Agent runtime and
time awaiting a human are not human effort. Compare similar work types, sizes,
risk, team capacity and periods; before/after movement alone does not establish
that AI caused the change. Do not infer hidden reasoning from transcripts or
collect it for this view. Structured execution/evidence metadata is sufficient.

## 8. Reliability and developer experience

**REL-01 Service reliability:** follow [SRE SLO guidance](https://sre.google/workbook/implementing-slos/).
Show the registered SLI's good/eligible event counts, SLO target, window and
remaining/consumed error budget. Burn rate compares observed bad-event rate to
the allowed bad-event rate in a stated window. C11 monitoring and C12 versioned
SLI/SLO definitions are required. Incident counts cannot reconstruct availability.

**REL-02 Incident impact:** show impact/restoration time and affected service
with open incidents visible. Ticket acknowledgment/resolution is retained
separately. Use confirmed C10/C11 links to connect incidents to delivery.
General service reliability includes failures unrelated to deployments; DORA
deployment recovery has a narrower population.

**DX-01 Team experience:** SPACE covers satisfaction/well-being, performance,
activity, communication/collaboration, and efficiency/flow. Use a small voluntary
team pulse and feedback-loop measurements (C13 plus C02/C05/C09), with response
coverage and aggregation safeguards. Repo activity supplies only some signals;
it cannot establish satisfaction, cognitive load or collaboration quality.
This is an optional later input, not a prerequisite for DORA or pipeline history.

## 9. Data trust and drill-down on every view

Every metric displays its definition/version, Product/Project and service scope,
period/cohort, source freshness, coverage, numerator/denominator or sample count,
unlinked/unknown records and dataset version. A source link opens authorized
underlying evidence rather than a public raw artifact.

Use explicit states: **available**, **provisional**, **not enough data**,
**not applicable**, and **access restricted**. Show the missing feed or mapping
that would make a view useful. Refresh failure leaves the previous authorized
snapshot visible with its age; it does not turn the old data into fresh data.
Product-wide rollups cannot silently omit an inaccessible Project and claim
complete Product coverage. Publish thresholds only as versioned, owner-selected
policies; do not copy illustrative legacy thresholds as universal requirements.

For each implemented view, its delivery story must record: exact population and
grain; formula/units; event clocks and boundary policy; source/field dependencies;
joins and missing-data treatment; correction/replay policy; authorized drill-down;
and an independent source-to-result fixture/oracle. A screenshot or a passing
connector test is not acceptance of a computed metric.

## 10. Delivery coverage

| Delivery slice | Views it can honestly support | Additional work beyond existing foundations |
|---|---|---|
| **Agreed first release: GitLab/Jenkins pipeline history** | Pipeline attempts, status, available duration, provenance, refresh/freshness and selected-window coverage | Native managed GitLab collection bridge, automatic pickup, publication, API, Product view and live qualification. This does not complete DORA |
| **Production throughput** | DORA-01/02 | Observed production deployment feed, service/environment mapping and commit→artifact→deployment lineage. Argo CD or ADP deployment receipts are candidates; their integration must be qualified |
| **Delivery stability** | DORA-03/04/05 and incident drill-down | Incident/intervention/restoration and unplanned corrective-deployment evidence; confirmed causal links and observation policy |
| **Flow and quality** | FLOW/QUAL and gate readiness | Backlog history, criterion/catalog/selection capture, test and coverage parsers, required gate set and versioned acceptance. Can progress independently of incident integration |
| **Costs and agent operations** | COST-01/02/04 and AGENT operational views | Governed execution/budget/usage exports and work attribution. Full shipped-unit cost/comparison waits for qualified delivery and relevant effort evidence |
| **Broader operating outcomes** | REL, DX and complete EI-01…06 comparisons | SLO monitoring, optional team/effort inputs, approved allocations and sufficient mature comparison cohorts |

Prioritize a useful view with a complete evidence path. Do not make every
collector or the full catalogue a dependency of the first release. Keep
unavailable DORA cards explicit until their required production/incident evidence
exists; a successful CI pipeline must never be displayed as a production delivery.

## References

- [DORA software delivery performance metrics](https://dora.dev/guides/dora-metrics/) — official current five-metric guidance, checked 2026-11-17.
- [Kanban Guide, May 2025](https://kanbanguides.org/the-kanban-guide/2025.5/) — workflow boundaries and four mandatory flow measures, checked 2026-11-17.
- [SPACE: The SPACE of Developer Productivity](https://queue.acm.org/detail.cfm?id=3454124) — multidimensional productivity research; background reference rather than a complete capture specification.
- [Google SRE Workbook: Implementing SLOs](https://sre.google/workbook/implementing-slos/) — service reliability measurement, checked 2026-11-17.
- [FinOps Framework: Unit Economics](https://www.finops.org/framework/capabilities/unit-economics/) — cost/outcome scope and unit economics, checked 2026-11-17.
- [Existing ADP outcome definitions](../../docs/engineering-insights/agentic-engineering-insights-overview.md#611-exact-definitions-and-collection-methods) and [v2 lineage](../../docs/engineering-insights/lineage-schema.md#11-requirements-and-test-analytics-v2) — preserve their metric and evidence identities.
