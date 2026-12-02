# Verification and acceptance procedure

**Delivery amendment:** [The POC flow](delivery-flow/README.md) uses code-only handoffs and one coordinated release campaign. Its [file plans](delivery-flow/planned-files.md) and [44-pair acceptance map](delivery-flow/acceptance-mapping.json) preserve all original criteria. Implementation checkpoints are not per-story deployment barriers.

This procedure supports the [canonical architecture](architecture.md), not an independent design. **Document validation is not live POC acceptance.** All future selectors in the 13 story designs remain planned; no cloud deployment, provider collection or production implementation is performed by this package.

## Reproduce the documentation checks

Working directory: repository root on `agent/issue-8887` (or the design PR revision). Prerequisites: Python 3, Git and the source commits retained in Git. Upstream inventory checking additionally needs a separate Apache DevLake checkout containing `6502e549f58eb40c40ccbcd39aab9bc8eea6616f`; `UPSTREAM_CHECKOUT` below is its local path, not an environment endpoint. Neither script accesses AWS or modifies application code. The inventory `--check` compares committed TSVs rather than regenerating them.

```bash
python3 docs/engineering-insights/devlake-poc/validate_design.py
python3 docs/engineering-insights/devlake-poc/audit_inventory.py --check
python3 scripts/check-public-docs.py
git diff --check
```

For the complete upstream/source-link check, set `UPSTREAM_CHECKOUT` to the separate checkout path first:

```bash
python3 docs/engineering-insights/devlake-poc/audit_inventory.py --check --upstream-root "$UPSTREAM_CHECKOUT"
python3 docs/engineering-insights/devlake-poc/validate_design.py --upstream-root "$UPSTREAM_CHECKOUT"
```

Expected results: every pinned tracked path/hash/classification and migration parent matches; all local Markdown links/anchors and available pinned source paths/line bounds resolve; all 13 story AC/SCN sets and EC-01–EC-10 coverage remain; the native plus declared functional-capability dependency graph is acyclic. The checker reports external source links separately rather than pretending a local file check verified them. Its DAG includes the named shared capability prerequisites; external leaf capabilities are owner handoffs, not assertions that an entire release epic is complete.

Publication additionally prepares all 14 issue bodies outside the repository, runs the existing issue-authoring validator in **draft/planning** mode, checks the 8 KiB limit, preserves all criterion IDs and compares each amended AC/SCN table with its story design. The historical review and optional-deployment amendment records identify changed/new rows. Existing IDs remain; S02/S10/S11 add three pairs, and epic EC-01/02/08/09 now include the optional-mode requirement and references. This is intentional: registered scope and owners remain unresolved, so a ready implementation-issue claim would be false. The requesting owner authorized merging the corrected design; execution readiness remains separately assessed. Optional `validate_design.py --issue-dir PATH` checks those prepared `.md` bodies; the supplied directory must contain `8887.md` and all 13 child numbers. GitHub readback then confirms exact body equality, immutable design links, unchanged native hierarchy/dependencies and unchanged issue state. No labels, flow registrations, gates or dispatches are added.

Existing bounded source checks, from repository root:

```bash
python3 -m unittest discover -s modules/insights/tests -p 'test_*.py'
python3 -m unittest discover -s modules/insights/schemas -p 'test_*.py'
python3 -m unittest discover -s modules/insights/authoring -p 'test_*.py'
```

These tests exercise current offline contracts and release checks, not the proposed cells/connectors. Dependencies may include the module's existing schema requirements; do not interpret a missing dependency as a failed live feature. Do not run Terraform plan/apply, deployment workflows, provider operations or cleanup merely to validate a design PR. Actual command outcomes are recorded in [validation results](validation-results.md); this procedure alone is not evidence of execution.

## S01 SCN-01: independent evaluation-contract review

**State: planned manual review; no named source, operator or acceptance owner has signed this contract.** The lead schedules this review before declaring S01 AC-01 ready for dependent resource work. Review the [contract](evaluation-contract.md), [machine-readable bounds](pilot-contract.json), [public readiness matrix](readiness.md), [canonical architecture](architecture.md) pinned at `a9c014f2537bf7956970e8484ce44f9b613104c8` and the *privately stored* owner/fixture manifest; a document-only check cannot substitute for owner interviews. Pin the actual reviewed revision and private-manifest revision in the decision receipt. Never copy source identities or private evidence into the public record.

1. **Check who and what is authorized.** The lead obtains independent acknowledgements from named build, connector, Profile, scope, source, Insights, DB/access, verification, operator and acceptance owners. The scope owner independently reads the Product/Project/catalog registration, two connection bindings and grants. Record exact private refs, authorizing actor, source-reader policy/realm and 14-day expiry; no fabricated IDs or assumed approvals. If any is unknown, mark the corresponding [readiness row](readiness.md) blocked with owner/action and affected stage, not failed for the entire offline package.
2. **Compare boundaries and modes.** An independent reviewer compares all four flag combinations against the pinned architecture: both absent/off leave ordinary ADP/Profile and native integrations working; connector-only saves Profile without Insights DB, jobs or grants; both on require additional current collection authority; collection-only is rejected. Compare separate connector/Insights infrastructure roots and state, ADP credential ownership, no static-token DSNs or gateway-table reads, S12 cell/grant authority and S13 current-read enforcement. Treat any missing bypass, mode or incompatible ownership rule as a review failure, not implicit scope expansion.
3. **Check bounded policy and staging.** Independently compare the two-tool/three-scope/30-day/two-concurrent/14-day proposal, interactive discovery 100/page × five pages × 30 seconds, at least four adversarial cells, per-cell batch ceilings of 100,000 rows and 100 MiB, and protected private/shared realm dependencies. Include same-tenant Project and foreign-tenant colliding native IDs; an unowned or unlabeled fixture cannot support an isolation pass. DB/access owner measures IAM renewal, TLS CA and headroom before approving the staging ceiling; unknown measurements block cell provisioning but not connector-only work.
4. **Check disable and finalizer before any resource.** Operator and S09 independently demonstrate scheduler/manual artifact-finalization authority and an external protected ledger before image publication; S02 demonstrates runtime finalization before cell provisioning. Approve or revise the proposed poll <=15m, request acknowledgement <=30m, disable fence/drain <=30m and escalation <=60m deadlines. Deny cleanup authority in the controlled review: expected result is no resource creation or a blocked/escalated cleanup, never a successful TTL-based cleanup. Inspect explicit holds, exact ownership and shared-state preservation. This step describes future operational proof; do not provision resources merely for this document review.
5. **Record an independently attributed decision.** Compare the retained #7295 W2/gateway-read gap, #8374/#8375/#8373 handoffs and V13 deferral with the lead's stage matrix. Record AC-01 and SCN-01 as pass, fail, blocked or not-run with requirements/source/contract/manifest revisions, reviewer identity in the private record, attempt, expected/actual observations, approvals, outstanding row/owner/action and any cleanup result. A missing owner, native fixture, IAM/headroom observation or independent review cannot be turned into pass by public-doc checks or a PR merge. The acceptance owner decides readiness separately from the developer's documentation check.

## S01 SCN-02: two-provider native comparison

**State: manual procedure planned; source-owner access and native fixtures not verified.** The [candidate field map](source-field-map.json) is source-inspected, not evidence of granted GitHub/Jira access. Before S10/S03 live work the lead obtains a signed private manifest identifying the *real* registered Product/Project, two permitted ADP connections (GitHub and newly supported Jira, or an explicitly revised provider), consent/auth mode, read scope, exact native fixture refs, policy descriptors, field-map/source revisions, fixture creator, independent observer and expiry. Do not publish identities, endpoint URLs, tokens, raw object content or evidence in this repository. One source, an invented registry entry or a declared OAuth scope without a granted board path fails AC-02; never label a synthetic object as observed native data.

1. **Capture independent native oracles first.** Under separate source-owner authority, read a permitted GitHub installation/owner and repository and a Jira board and issue through their *native* APIs. Record raw response digests, native IDs and namespace, versions or observation-only digests, board ProjectId, issues' original status/type and timestamps, owner-supplied exclusions, source-reader grants, provider/cell policy and UTC observation times in the protected manifest. Verify authorization through the actual registered connection, not DevLake's local connection ID; reconcile installed GitHub app authority separately from user credentials. Jira OAuth `read:jira-work` is a declared scope, not proof the Agile board endpoint is reachable.
2. **Compare what the connector actually returns.** The reviewer independently reads [the pinned map](source-field-map.json), traces `listGithubRemoteScopes` installation/user/owner branches and `queryJiraAgileBoards` `startAt`/`maxResults` pagination to their pinned source, then compares the native oracle with typed Profile pages under current ADP binding/generation and broker context. For each of two providers, assert exact object count or declared partial/unavailable coverage, native ID/namespace, actual revision or observation-only digest, nullable fields, identity-preserving rename, field types and native-to-common issue status with unmatched values explicitly unavailable. Jira's native ProjectId must not become ADP Project ID; equal issue titles cannot merge identities. A missing second source fails cross-tool normalization rather than being replaced by a dashboard screenshot.
3. **Probe adversarial and failure paths within the approved fixture budget.** Use two tenants, two Projects in one tenant and shared/private evidence within one Project, including colliding native IDs and mixed-policy relationships. Check current grants before each page and final Profile save; reject foreign-tenant, foreign-Project, private/shared leakage, wrong namespace, revoked grant, stale generation, changed revision and missing classification without writing authorized results or public totals. Independently compare raw/policy oracles and saved Profile snapshots; a status code alone does not prove no data leaked. Manual Profile choices remain unchanged, connector-only Profile save works without any Insights DB, and no collection starts without a separate explicit grant.
4. **Bound and close the attempt.** Use at most two primary connections, three primary scopes, 100 records/page, five pages, a 30-second interactive operation, 30-day lookback and two concurrent historical jobs *only if separately authorized*. Pin pagination cursors and clock, record response/denial counts and a bounded poll deadline; timeout, rate limiting, absence and truncation are partial/unavailable, never complete. Source owners revoke temporary fixture grants and reconcile owned fixtures/held evidence against the private manifest; do not create cloud resources to run this document check. Record AC-02/SCN-02 pass, fail, blocked or not-run with source/mapper/contract revision, attempt, expected/actual native observations, private evidence and cleanup. Independent source-owner verification and acceptance-owner decision remain outstanding until actually executed.

## S01 SCN-03: independent measurement-plan review

**State: planned manual acceptance-owner review; no 48-hour source campaign or billed-cost observation has run.** Before measurements, the acceptance owner and an independent verifier inspect [measurement plan revision 1](measurement-plan.md), [pilot bounds](pilot-contract.json), [source map](source-field-map.json), and the private approved scope/fixture/retention and clock-skew manifest. Pin the reviewed contract, code, map, source, schema, target and policy revisions. A synthetic offline calculation checks the rule, not actual freshness or financial cost.

1. **Freeze the oracle before collection.** The source owner records exactly 20 intended native updates across *both* approved providers, with first-to-last source-event timestamps spanning at least 48 hours, expected native IDs/revisions/links, policy/reader, exclusions and a separately verified UTC clock. Capture native responses and hashes independently of the connector. Approval must precede provider work; record any unavailable native timestamp as unavailable freshness rather than replacing it with collection or report time. Include selected Profile resource facts and no inferred work or cost from points or PR count.
2. **Check the sample and denominator.** The verifier reconciles each of the 20 intended updates to its native fixture, source observation, sealed generation, admission, qualified publication and first authorized served API/CLI or Profile readback, retaining intervening timestamps. Compute nonnegative per-update source-to-result lags after *approved measured* clock-skew correction. Sort exactly 20 lags and use item 19 (nearest-rank p95); <=15 minutes only passes if every selected update is accounted for over >=48 hours. For an illustrative **synthetic** fixture of 19 lags of 14 minutes and one of 30 minutes, p95 is 14 minutes; 18 of 14 plus one of 16 and one of 30 gives p95 of 16 minutes and fails. A missing twentieth update, missing native timestamp or unreadable authorized result is incomplete/unavailable, never a smaller denominator or a passing 19-item sample.
3. **Reconcile coverage and measure cost separately.** For each provider/cell/realm compare *source-owner-enumerated* permitted native records and relationships at the frozen cutoff to exact sealed hashes, immutable admitted versions and served result counts. Show excluded, missing, conflicting and restricted evidence separately. Reject duplicated updates and any private/foreign record changing shared totals, denominator, coverage, freshness or pointer. An empty/unavailable independent oracle makes the coverage ratio unavailable. Separately compare observed per-job CPU/memory, concurrency, per-cell storage, provider/API quota, renewable IAM/TLS and itemized incremental charges to the operator-approved pilot ceilings, including idle/retained cost and estimated versus billed basis. Unknown cost/attribution is unavailable, never USD 0 or an approved-budget pass.
4. **Bound the run and record the decision.** No more than two primary connections, three scopes, two concurrent collections, 30-day lookback and the 14-day expiry; stop before 100,000 staging rows/100 MiB per cell/batch, proposed 2 vCPU/4 GiB per job, 10 GiB per cell or total USD 100 are exceeded. The DB/operator and acceptance owners must first approve or revise those *proposed* limits against measured headroom and charges. Poll the real served route only within an approved bounded observation deadline; freeze clocks, pagination, source revisions and identities before retrying. At expiry/abort/rejection invoke the qualified ledger finalizer, independently check exact owned-resource absence, holds, retained evidence and residual cost; do not create validation infrastructure for this review. Record AC-03/SCN-03 attempt, revisions, numerator/denominator, p95, expected/actual independent observations, missing inputs, pass/fail/blocked/unavailable/not-run, private evidence ref and cleanup. The acceptance owner signs the decision independently; a document test or merged PR cannot satisfy it.

## Fixture and determinism contract

S01 records a private run manifest with named owners, registered tenant/Product/Project/source refs, allowed workloads/connections, policy descriptor/epoch, binding generation, cell routing revision, exact source/code/image/schema/mapping/requirement/catalog revisions, clock/cutoff/rounding rules, spend/connection/CPU/memory/API/time/byte limits and expiry. Public documents contain only fictional fixtures and sanitized evidence references.

Use at least these isolated logical fixtures (names are illustrative, not registered identities): tenant A Project A1 shared realm; A1 private execution-evidence realm; tenant A Project A2 shared realm; tenant B Project B1 shared realm. Reuse colliding native IDs and source-local record numbers. Register actual identities through normal control-plane APIs; forged request IDs must not create them. Separate the primary two-connection/three-scope sample from separately approved adversarial fixtures and keep at most two collection jobs concurrent. A private contributor must not influence shared coverage or publication state even when both records are in A1.

The oracle is independently read native source/DB/object/ledger state, not a copy of the mapper output. Pin source revisions and intended test selection; record expected before actual output. Controlled clocks drive expiry/correction ordering. Use deterministic barriers around load/persistence/acknowledgement/release, bounded waits and explicit cleanup—not sleep-only race tests. Freeze privacy/rounding/revision selection before measuring. Every assertion names a plausible wrong result (foreign payload, duplicate charge, inherited acceptance, skipped update, stale grant, advanced partial pointer) that fails the check.

## Acceptance execution order

| Stage / stable criteria | Actual entry point and independent observation | Required result / cannot substitute |
|---|---|---|
| S01 AC-01–03 / EC-01 | Named-owner review plus independent source/registry/DB readiness manifest and frozen evaluation contract | All unresolved facts have owner/action/blocked step; design prose is not native-source access proof. |
| S09 AC-01–03 / EC-02 | Declared CI clean build twice; inspect package/image content and scoped ECR digest readback | Actual extracted code, all pins/patches/checks/architecture; failed build/upload produces no deployable receipt. |
| S12 AC-01–03 / EC-10 | Mounted gateway auth/scope routes with controlled registered destinations and policy matrix | Forged tenant/Project/destination/audience/realm denied before any persistence; no dependency on S02 provisioning. |
| S02 AC-01–04 / EC-02, EC-10 | Authorized installed runtime, real physical DB connections for every client, SQL grants and cell role S3/KMS probes | Renew IAM after >15m and STS rotation; wrong CA/hostname/foreign DB/objects denied. Open sessions and policy simulation do not count. |
| S10 AC-01–03 / EC-08 | Real gateway → tenant Go API → broker → two native providers, traced extracted functions | Native oracle agrees; installation/auth/namespace/pagination preserved; rotated/revoked late result discarded. |
| S11 AC-01–03 / EC-09 | Served Profile browser, independent API readback and installed CLI | Saved typed facts/provenance, manual-value conflicts, redaction/resume and Profile save with Insights disabled. |
| S03 AC-01–03 / EC-02 | Explicit grant → cell worker; native-to-raw/tool/domain reconciliation and baseline metric calculation | All permitted fixtures accounted for once/excluded, no private/shared raw leak or invented history/links. |
| S04 AC-01–03 / EC-03 | Exporter → actual #8374 sink; independent stored object-version/hash/checkpoint readback | Current scope/closure, identical replay once, conflict quarantine, crash-safe checkpoint and explicit gaps. |
| S05 AC-01–03 / EC-04 | Real source/CI/artifact/dev receipts plus separately recorded assessment | Exact criterion revisions, wrong digest denied, fail/pass attempts retained and planned missing instance not complete. |
| S13 AC-01–03 / EC-10 | Controlled admitted fixture → actual authority/storage/reader/API/installed CLI; revoke behind load barrier | No response bytes after pre-release revocation, current checks on cache/page/history/export; does not wait for S06. |
| S06 AC-01–03 / EC-05 | Real authorized work/cost publisher → immutable qualified dataset → API/installed CLI | Independent decimal ledger/count agree; select logical revisions, dedup realm/Portfolio copies; previous shared pointer survives invalid private/oversize/partial attempt. |
| S07 AC-01–04 / EC-06, EC-10 | Full chain with 20 updates over ≥48h, bounded faults and second-upstream/rollback run | Every update accounted for; nearest-rank sample p95 ≤15m; actual resource/cost, concurrency, isolation and IAM negatives. |
| S08 AC-01–03 / EC-07 | Independent owner decision review; actual ledger-driven owned cleanup and retained-read denial | Three separate reuse decisions, evidence-backed follow-ups, interruption/resume and absence/hold/expiry verification; shared state preserved. |

Freshness starts at the independently recorded native source update and ends at first authorized published-result availability, with capture/admission/publish/read timestamps retained. For exactly 20 ordered lags nearest-rank p95 is element 19; a missing update fails completeness instead of being removed from the denominator. Report clock skew, provider source latency, query distribution and estimate-versus-billed cost uncertainty. Keep actual 48-hour observation and primary/adversarial load bounds; do not compress them into a unit test.

## Isolation, failure and lifecycle proof

Every boundary needs both authorized positive and unauthorized negative cases: discovery, broker delegation, raw/diagnostics, DB role/schema/sequence/default grants, S3 list/read/version/write, KMS decrypt/data-key context, immutable admission/nested artifacts, projections/quality reports, publication pointers, API/CLI/cache/pages/history/download/export. Use tenant B, same-tenant Project A2, private A1 evidence, colliding IDs, concurrent calls, body-forged roles/paths/cells and authority outage. Independently inspect that unauthorized effects/bytes do not exist; a 403 alone does not prove no earlier write.

For final read revocation, block after object bytes are buffered and before the final authority decision; commit source/evidence/Project revocation through the normal authority route, then release the barrier. Assert no body bytes and no usable stale cursor, and verify a separately authorized reader still works. Final authorization is the release linearization point; already sent data cannot be recalled. Repeat with retained old datasets, caches, exports and invalid policy epochs.

For IAM renewal, instrument connection attempts without logging tokens. Expire the token age, close the pool’s physical connection and reconnect with the same running process; then refresh underlying temporary AWS credentials. Repeat for writer, exporter, migration tool and gateway migration/runtime clients selected in the POC. Test wrong CA/hostname, foreign role/database/object, expired grant and reconnect after failure. No stored DB-password fallback, ambient-role substitute or Pod restart proof.

Crash injection covers submission before acknowledgement, before/after durable seal commit, between export pages, object commit before checkpoint, acknowledgement before reporting, pending dataset before pointer, and pointer update before independent receipt. Recovery replays the durable journal and compares canonical identity/hash; no duplicates, silent gap advancement or false complete pointer. Restricted invalid publication cannot change any shared data, coverage, freshness or visible status.

Cleanup starts with verified scheduled/manual authority and a protected ownership/retention ledger before resource creation, not a namespace deletion. It covers raw/tool/domain and sealed batch state, roles/grants/jobs/volumes, object versions/delete markers/old manifests, datasets/exports/quarantine/cache/spill/logs, source fixtures, images and backup holds. Inject one deletion failure and verify resume plus independent absence/retention. Preserve shared PostgreSQL, ADP DBs/other tenants, connections/vault and required retained evidence. Physical shared-backup expiry is separately owned and reported; revoked readers remain denied.

The scheduled artifact finalizer also supports a normal-completion handoff through
`campaign_cleanup.py --plan docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json`.
The existing finalizer environment opts in with `ADP_DEVLAKE_NORMAL_COMPLETION=true`;
without it, scheduled expiry behavior is unchanged. Before enabling it, the
coordinator must bind the sealed pilot manifest's `dispatch_revision` separately
from its source and definition revisions. The handoff verifies that sealed
campaign and independently reads the exact pilot run, attempt, qualification job
and successful artifact. It checks all 41 pilot results and native predicates
before conditionally recording `normal_completion`, with the artifact digest and
sealed manifest digest, in the protected finalizer ledger. No caller-supplied
success flag or closure verdict authorizes this transition.

Subsequent scheduled runs resume the durable request, including after a lost
acknowledgement, without requiring the pilot artifact to remain available.
Existing abort/failure/expiry requests are never replaced. Expiry cleanup does
not require the plan or pilot readback. This path retires **registered artifacts
only**, preserves approved holds, and still refuses retirement when optional
resources need an unimplemented qualified finalizer. It does not establish full
S08 cleanup or qualified closure. The controlled entry-point regressions are
`python3 -m unittest modules.insights.tests.devlake_poc.test_campaign_cleanup -q`;
they use storage, workflow and registry doubles and do not run live cleanup.

### Accepted cost forecasts

An optional private campaign-source `cost_estimate` selection contains absolute
`definition` and `config` paths for the existing accepted evaluation-definition
reader. The native accepted plan must bind that definition to the campaign, code
revision and current requirement revision. In its
`approved_limits_retention_rubric_and_evidence_refs` readiness record, the
`details.cost_estimate` object has `schema_version: "campaign-cost-estimate/1"`,
the exact `campaign_id` and `source_revision`, UTC `starts_at` and `through_at`,
`currency: "USD"`, `items`, and `total_usd`. The five `items` keys are `compute`,
`storage`, `transfer`, `provider`, and `retained`; each requires a decimal-string
`usd` estimate and a nonempty `basis`. The total must equal their sum and not
exceed the separately approved ceiling, which cannot exceed the frozen pilot cap.
The forecast must be accepted before its
period starts, and its period must cover the planned campaign through expiry.
An explicit zero is still only an accepted forecast, not a measured free service.

The initial campaign snapshot is sealed before source inventory and fixture
effects. The inventory publisher independently reads native acceptance and seals
the forecast, its readiness record and acceptance receipt in private storage.
Restart validation binds them back to that same initial snapshot without needing
the old token or rereading the original local definition files. Operating batches
expose only the numeric forecast, period and proof/revision digests; private
assumptions and credentials are not copied into batch observations. Changed
amounts, missing categories, foreign pins, unrecorded acceptance and altered
private proofs are refused.

`--pin-inventory` seals evidence; it does not admit collection. The workflow's
separate `--preflight` still refuses the incomplete producer set before storage
or fixture effects. Accepted estimates populate only `cost_usd.estimate`;
`billed` remains unavailable. Tagged daily charges are not a fully attributable
campaign bill, resource samples are not whole-attempt peaks, and no additional
pilot or closure pass is enabled by a legacy forecast. Run the controlled entry-point and restart tests
from the repository root with the existing Insights CI dependencies:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_cost_estimate_source modules.insights.tests.devlake_poc.test_operating_batch_source -q
```

#### Explicitly calculated estimates

The measurement plan permits actual cost **or a clearly identified estimate**.
To qualify S07-AC-01 on the latter basis, the native accepted evaluation definition
must also contain `cost_calculation`. This is an opt-in calculation, not an actual
bill or an approval inferred from a comment. It has `scope:
"accepted-campaign-cost-calculation/1"`, the forecast's exact `campaign_id`,
`source_revision`, `starts_at`, `through_at`, `currency` and `total_usd`, plus
`items`. Its period must cover the sealed launch, the entire 48-hour sample and
expiry, and be between 48 hours and 16 days (including setup).

Each of the five forecast categories requires 1–64 line items. Each item has
`unit`, `quantity`, `unit_rate_usd` and `basis_sha256`; the last is the SHA-256 of
that category's private forecast `basis` text. Quantities and rates are
nonnegative decimal strings with at most nine integer and six fractional digits.
Units are `instance-hour`, `vcpu-hour` or `gib-hour` for compute; `gib-month` or
`request` for storage and retained costs; `gib` for transfer; and `request` or
`user-month` for provider charges. Inventory publication independently recomputes
quantity × rate, rounds each category upward to six decimal places, and requires
the category amounts and total to match the accepted forecast. The private basis
must account for ownership, pricing assumptions, setup, idle time and retention
through authorized cleanup; unknown inputs cannot be represented as zero.

The protected operating observer restores the sealed calculation and its native
acceptance receipt. Its consumer rechecks acceptance, campaign/revision pins,
arithmetic and period coverage. A pass additionally requires complete served-query,
storage and independently bounded whole-attempt CPU/memory evidence in **every**
window, and all 20 frozen updates meeting the unchanged freshness contract.
The cost result explicitly records `qualification_basis:
"accepted-calculated-estimate"`; `billed` remains unavailable. Independently
attributed charges above the estimate invalidate that estimate, while known budget
or resource violations remain failures even if other evidence is missing.

This enables only S07-AC-01's estimated-cost route. The remaining missing
producer/oracle chains still prevent preflight admission and aggregate original-41
pilot/original-44 closure qualification; S08 cleanup is not qualified by this
calculation. The controlled test below exercises publication, empty-directory
restore in another interpreter, protected artifact readback and both consumers,
including missing, foreign and altered evidence. It performs no live billing or
campaign operations:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_cost_calculation -q
```

The accepted evaluation definition can optionally select `billing_attribution`
with scope `accepted-exclusive-account-daily-billing/1`. This restricted source
compares campaign-tagged charges with all charges in the selected AWS account for
the same finalized UTC days. Its contract contains the exact `campaign_id`,
`source_revision`, billing `selection_sha256`, `starts_at`, `ends_at`, decimal-string
`estimate_usd`, and `categories`. The five forecast categories must each select
`selected-aws-account-only`; this source does not support off-account provider
billing. The selection digest uses the existing billing account/role/connection
selection. The period must match either the planned 48-hour observation or the
complete accepted forecast's `starts_at` / `through_at` interval, including setup
and the campaign expiry. Both ends must be at UTC midnight. Read-only billing is
bounded to 16 days, allowing setup alongside the 14-day expiry; this does not
extend campaign execution authority. The estimate must match the accepted
forecast and approved cap.
Native acceptance must precede the observation; private configuration alone does
not authorize this selection. Existing definitions without it remain compatible.

Inventory publication validates these pins and the forecast before effects.
Cumulative reconciliation reads campaign-tagged billing before and after an
account-wide read grouped by charge type. It requires matching nonnegative USD
totals for every day and refuses credits, refunds, unknown adjustments, extra
account charges, missing pages/days, changed authority and changed readback.
Estimated account days stay pending without sealing a receipt. The receipt is
conditionally persisted and independently read back; replay validates the exact
inventory-bound acceptance without issuing new billing calls. It contains only
the accepted definition receipt, daily charge totals and read time, not private
forecast assumptions or credential selections.

The resulting `cost_usd.attributed_period_usd` is **period-only attribution**, not
complete campaign billing. It does not establish setup/idle charges outside that
period, retained costs through authorized cleanup, or all provider costs. The
conservative billed lower bound remains available for detecting budget breaches;
`billed` stays unavailable, and S07 and full closure cannot gain a pass from this
proof. Controlled tests cover native response refusals, pending billing,
lost-acknowledgement reconciliation, read-only replay and pinned consumption:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_attributed_billing_source -q
```

When the finalizer environment supplies the same `ADP_DEVLAKE_BATCH_SOURCE_CONFIG`
used to seal the campaign source inventory, scheduled and manual campaign cleanup
also retire its admitted collector Jobs before retiring images. The corresponding
CLI option is `campaign_cleanup.py --source-config /private/campaign-source.json`;
the selected file must be private and outside the repository, and the runner must
have the selected kubeconfig and `kubectl`. The source selection must match the
sealed inventory; changing source identities is not a cleanup override.

Admission now persists each Job's immutable Kubernetes UID before the final
Product recheck. Cleanup checks that identity and uses UID/resource-version
preconditions with foreground deletion. It independently reads the Job and all
Pod owners in the namespace before recording absence in the private checkpoint
store. Lost deletion acknowledgements are reconciled by readback; failed requests
have a 60-second lease and at most three attempts. A remaining Pod, changed UID,
truncated inventory or unavailable ownership prevents an absence receipt. Cleanup
and admission compete for one immutable, conditionally written creation
reservation per campaign Job, shared across observation windows. Cleanup closes
that reservation before checking absence. If a creator already owns it, cleanup
waits for the same owner's durable cancellation or independently read Job UID;
it cannot finish merely because the Job is not visible yet. An admission paused
before reserving creation cannot create after cleanup wins the reservation.
The creation reservation does not expire: a lost creator or an ambiguous create
without confirmed readback remains unresolved and requires operator
reconciliation, rather than a blind retry or a timed release. The 60-second lease
above applies only to deletion attempts. Earlier Jobs without a durable UID
cannot be adopted by name for deletion.

This removes only campaign Jobs and their owned Pods, including while collection
flags are off. It does not remove namespaces, databases, IAM roles, Secrets,
ConfigMaps or retained evidence, and it does not qualify S08-AC-03. Full optional
resource removal, retained-read policy and shared-state preservation oracles still
require implementation. Run
`python3 -m unittest modules.insights.tests.devlake_poc.test_workload_cleanup -q`
for controlled native-transport, private-restart and finalizer-entry-point tests;
these are not live cleanup evidence.

The same sealed source configuration can include `optional_workloads`, keyed by
each registered optional intent (`connectors` or `collection:<cell>`). Each entry
contains the private absolute `kubeconfig` path and `state_sha256`, the exact
SHA-256 of that intent's Terraform state. The selected finalizer reads only the
registered state key from the account's existing Terraform bucket, checks the
sealed digest, and checkpoints the Deployment UID before requesting deletion.
The actual Deployment must also match the registered image. UID/resource-version
preconditions prevent deleting a replacement. Restart uses the private ownership
checkpoint even if the original state object is subsequently unavailable;
ReplicaSet and Pod readbacks must confirm removal before an absence receipt is
stored. Deletion acknowledgements alone are not evidence of absence.
The selected finalizer needs read access to that Terraform object and Kubernetes
read/list access for those workloads plus Deployment deletion permission; this
code does not grant those permissions or fall back to another connection.

After Deployment retirement, the campaign finalizer checks the same pinned state
for each registered Service, service account, network policy, namespace, IAM role
and inline role policy. Native Kubernetes UIDs, IAM role IDs and policy documents
must agree before cleanup. Unknown IAM attachments or namespace occupants prevent
removal of their dependencies. Deletes have durable bounded attempts and native
readback; restart does not adopt replacement resources. Shared IAM policies and
retained databases, CA ConfigMaps and evidence are never deleted by this path.
The selected finalizer additionally needs Kubernetes API discovery, namespace
resource listing and deletion of the registered resource kinds, plus IAM role
inventory/dependency reads and deletion of the registered role and inline policy.
No permissions are granted by this code.

For a completely absent owned inventory, the protected ledger and private store
record matching `optional-owned-resource-absence` receipts. This permits artifact
retirement for an emptied connector namespace. Collection cleanup can instead keep
the pinned namespace and CA ConfigMap under a preaccepted retention record. It emits
`optional-owned-resource-disposition` with outcome `retained`, never an absence
receipt for those objects. All other registered resources must be independently
absent. Shared database cost remains explicitly unverified; no full S08 pass follows
from this narrower disposition. Without the accepted record, cleanup still refuses
to delete a namespace containing retained references.

The private campaign source configuration may select this path with
`optional_namespace_retention: {"definition": "/private/evaluation.json", "config": "/private/evaluation-source.json"}`.
These are owner-only absolute files using the existing S01 evaluation-definition
source format. The sealed campaign manifest must select that immutable definition.
Its native accepted plan and requirement revision must match, and acceptance must
precede the pilot workflow. This reuses launch acceptance; it does not require a
new finalization approval. A changed or superseded acceptance is refused.

Within the accepted readiness record for
`approved_limits_retention_rubric_and_evidence_refs`, set `state` to `recorded` and
place policies in `details.optional_namespace_retention`, keyed by the canonical
SHA-256 of each retained collection intent. Each policy contains:

- `scope: "optional-namespace-retention/1"` and the matching `intent_sha256`;
- `namespace` with its exact `name` and Terraform-owned `uid`;
- `ca_configmap` with its namespace-qualified `name`, native `uid` and
  `content_sha256`, the canonical JSON digest of its `data` and `binaryData` maps
  (use an empty map for an absent field);
- `retained`, exactly matching the protected intent's database and CA references;
- nonempty `owner`, `classification` and `purpose`, plus a future `expires_at`;
- `remaining_cost: {"namespace": "no-workloads-or-volumes", "shared_database": "unverified"}`.

Acceptance pins the readiness record's digest, not a manually stamped comment.
Cleanup checks namespace and ConfigMap identity and content before effects, then
requires that only the accepted CA and Kubernetes default namespace objects remain.
It persists matching private/protected receipts and repeats native acceptance and
resource readback after restart. Missing, altered, foreign or expired retention
cannot produce a current retention result; it never authorizes deletion of retained
data. A historical receipt remains historical after expiry.

The independent finalized infrastructure source accepts an optional
`optional_cleanup` configuration containing private absolute `campaign_store` and
`campaign_sources` paths. It checks the sealed source selection, both receipt stores
and current resource absence without executing deletes. This remains partial S08
evidence: retained-read policy, full shared-state preservation and holds are not
qualified, and S08-AC-03 still cannot earn a pass.
Run `python3 -m unittest discover -s modules/insights/tests/devlake_poc -p 'test_optional*_cleanup.py' -q`
for controlled Terraform/IAM/Kubernetes transports, interrupted deletion, private
restart, protected campaign CLI and independent readback coverage. These checks
do not authorize or perform a live deployment or cleanup.

Protected optional-resource deletion attempts also retain their finalizer job's
run, attempt, mode and source/dispatch revisions in the private checkpoint before
the delete. Restart preserves the original context rather than attributing old
effects to the retrying job. The independent infrastructure reader verifies each
recorded job and its time interval against native workflow/job readbacks, then
binds a sanitized `optional_removal_execution` summary to the sealed removal
history. Legacy attempts without job context remain unattributed; a missing
observation remains unknown even if a later read finds the resource absent.
`complete` in this summary describes only the recorded deletion executions, not
all cleanup obligations or S08 acceptance. The pinned closure consumer preserves
that distinction. Run `python3 -m unittest modules.insights.tests.devlake_poc.test_optional_removal_execution -q`
for controlled native readback, process restart and attribution-refusal checks.

For selected shared application tables, the private campaign source configuration
can also include `shared_state` with `database` and `relations`. `database` uses
the existing independent IAM database-reader fields (`host`, `database`, `cell`,
`resource_id`, `username`, `writer_username`, `ca_path`, `region`, `account`,
`role`, `worker_role`, `label`); its reader and role must differ from the worker's.
`relations` is a sorted, unique list of explicit lower-case `schema.table` names,
with at most 64 tables and 100,000 rows per table. Select the shared tables that
must remain unchanged, not collection tables that the campaign is expected to update.
This selection is sealed in the source inventory before campaign effects.

The campaign cleanup entry point reads these tables before retirement in one
read-only, repeatable-read PostgreSQL transaction. It hashes row contents, retaining
duplicates, and records table identity and column-definition hashes. Row security
cannot silently hide rows: a reader without complete access fails the observation
rather than producing partial preservation proof. The baseline lives in the private
checkpoint store, and its digest is bound to the protected finalizer ledger before
retirement. A restarted process reuses it; an interrupted baseline observation is
unavailable and is never replaced by a post-cleanup snapshot. Observation failure
does not prevent cleanup once that unavailable result is durably recorded.

The same transaction hashes view and materialized-view definitions, column/default
metadata, rules, triggers, and routine definitions across non-system schemas. It
includes overloaded functions, procedures, aggregates, routine permissions/settings,
and procedural-language metadata without executing any view or routine. Only a
digest, schema version and entry count leave PostgreSQL; private definition bodies
are not published. More than 10,000 program entries makes the observation unavailable
rather than silently truncating it. The independent readback reports `programs_status`;
changed definitions fail cleanup evaluation even when table data is unchanged. Older
sealed snapshots without this field retain unavailable program coverage and are never
replaced by a later baseline. This is definition coverage, not verification of external
routine libraries or complete shared-service preservation.

The independent infrastructure observer uses the existing `optional_cleanup` paths
to reread the sealed baseline and selected tables. It reports unchanged, changed,
or unavailable; it does not claim that cleanup caused a detected change. Changed
snapshots produce a failing S08-AC-03 receipt that the pinned closure reader must
preserve. Unchanged or unavailable snapshots remain `not-run` for the full criterion:
selected table data alone does not prove complete shared-service preservation,
disable behavior, current retained-read policy, or retention costs. Neither full
S08 qualification nor successful campaign startup is enabled by this observation.
Run `python3 -m unittest modules.insights.tests.devlake_poc.test_shared_state_source -v`
with the collection CI dependencies (`pgserver==0.1.4`, `psycopg[binary]==3.3.6` and
the Insights schema requirements) for controlled cleanup/restart transports and
isolated PostgreSQL checks. No live database or cloud access is needed.

An optional private `retained_reads` selection observes retained results against
current native Project access. It contains `served`, `control`, and `probe`.
`served` uses the existing served-result `source_revision`, `gateway` and
`bindings` fields; its `gateway` omits `authorization`. Each selected user has a
distinct `user_id` and private `authorization` bearer. The exact HTTPS result URL,
tenant, Product, Project, dataset, as-of time and frozen result references are
sealed in the campaign inventory. Tokens may rotate, but the independently read
native user and tenant must continue to match. Do not put tokens or real identities
in a public configuration example.

Before cleanup, the observer calls `/auth/me`, the native Product/Project Profile
route, and the pinned Insights result route for both users. Both must observe the
same Profile configuration/revision and complete result. The private baseline is
bound by digest to the protected cleanup ledger before retirement; restarts reuse
it rather than capturing post-cleanup data. An unavailable baseline stays
unavailable and does not prevent cleanup after its state is durably recorded.
The existing independent `optional_cleanup` readback then compares current access:
the control user must still read unchanged data, while a probe whose native Project
access is denied must also be denied the retained result. Authentication failures,
generic errors, foreign identities and unstable observations cannot prove denial.
This observer does not change permissions; an authorized fixture/provider owner
must exercise the access transition separately.

A readable retained result after native Project denial produces a failing
S08-AC-03 receipt, as does changed control data. The pinned closure consumer
preserves these failures. Matching denials are reported as scoped `verified`
observations but still yield `not-run` for full S08; unchanged permissions are
`not-exercised`. This does not qualify source/evidence dependency revocation,
cached or exported results, final-read races, all shared-service preservation,
disable behavior or retention costs. From the repository root, with the same CI
dependencies, run the controlled CLI, restart and closure tests:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_retained_read_source modules.insights.tests.devlake_poc.test_closure_campaign -v
```

No live access transition is performed by these tests.

### Disabled deployment observations during cleanup

The private campaign source configuration may select `disabled_mode` to observe
the deployed flags instead of trusting the cleanup runner's environment:

```json
{
  "disabled_mode": {
    "kubeconfig": "/private/observer.kubeconfig",
    "namespace": "adp",
    "deployments": [{
      "name": "gateway",
      "uid": "00000000-0000-0000-0000-000000000001",
      "container": "gateway",
      "image": "registry.example.test/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }]
  }
}
```

Use the selected cluster's existing read-only access. Select every relevant
Deployment separately; the observer makes no claim about omitted components.
It reads bounded Deployment, ReplicaSet and Pod inventories, follows controller
ownership, checks rollout completion and ready running containers, and compares
each runtime image ID with the selected immutable leaf-image digest. Both
`FEATURE_DEVLAKE_CONNECTORS_ENABLED` and `DEVLAKE_COLLECTION_ENABLED` must be
explicit literal `false` values in the selected template and running containers.
Missing or dynamically sourced flags cannot prove the image's effective setting.
An incomplete rollout, changed inventory, foreign owner, truncated list or
unavailable API remains unavailable. Terminating replicas are not silently
excluded while they can still run.

Before retirement, the observation is stored privately and its digest is bound
to the protected finalizer ledger. Retries reuse that baseline; a process that
started but did not seal its observation cannot capture a later disabled state as
the original baseline. Independent post-cleanup readback repeats the inspection.
An enabled flag observed before or after cleanup produces a failing S08-AC-03
receipt that the closure CLI and private receipt store preserve. Unavailable
observations do not prevent cleanup, but never count as disabled. Only digests
and scoped outcomes leave the observer; container environment values are not
published or persisted.

Matching disabled flags remain partial `not-run` evidence for full S08. They do
not prove request fencing, zero provider calls, continuously disabled operation
between reads, all shared-resource preservation, or retention costs. They do not
enable qualified campaign startup or closure. Exercise the actual cleanup and
closure entry points with controlled Kubernetes transport from the repository root:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_disabled_mode_source modules.insights.tests.devlake_poc.test_closure_campaign -v
```

Closure aggregation uses the independently read pilot, all 44 required criterion
results and the native requirements/authority/operation predicates. A failed
criterion or native predicate produces `fail`; skipped/not-run criteria and
unavailable prerequisites produce `incomplete`. A completed native predicate
inspection is not reported as an absent future machine verdict. Only all-pass
inputs can produce a qualified envelope, which is checked again by the native
consumer contract before publication. This aggregation logic does not supply
the still-missing per-row producers or full S08 cleanup oracle; unit aggregation
fixtures are not evidence that the complete qualified campaign path exists.

### Review correction procedures

- **R1 / S03 SCN-01/03, S04 SCN-01/03, S07 SCN-02:** independently capture B1 native bytes, links and digests before collection. Block at the sealing transaction and test crashes before and after its commit. Verify incomplete versus sealed state and deny a stale-generation write. During paginated B1 export, run B2 edits/deletes against the workspace; kill/restart export between pages and before/after admission acknowledgement. Compare every B1 item and relationship to the original native oracle, distinguish B2, preserve the pinned mapper, reject conflicting replay, and refuse normal retirement before full manifest acknowledgement. Test staging row/byte ceilings and current-grant revocation without exposing restricted diagnostics. A volatile SQL snapshot is not a passing handoff.
- **R2 / S02 SCN-01/02, S03 SCN-01, S09 SCN-01, S07 SCN-03:** inspect the independently selected raw/tool/domain/dynamic/staging schema closure against the built manifest. Apply migration with the migration role; read back version/guards/grants. Run first and newly admitted scopes as DML-only worker. Remove or incompatibly version a fixture schema through the authorized migration harness: runtime returns migration_required before provider requests/mutation, without fallback. Probe CREATE/ALTER/DROP as worker and independently inspect unchanged schema. Repair through the migrator and repeat collection; include rollback compatibility and missing guard detection.
- **R3 / S01 SCN-01, S09 SCN-02/03, S02 SCN-01/03, S07 SCN-02, S08 SCN-03:** qualify the bootstrap finalizer before artifact publication, then runtime handlers before provisioning. First deny scheduler/ledger/authority and assert zero resource creation. Inject partial installation failure between intent and receipt; separately fail/exhaust retries, abort and expire a pilot before S07. Observe actual scheduled/manual execution, fence new/stale work, interrupt a deletion and resume from protected checkpoints. Compare exact owned-resource absence and foreign-resource/hold preservation. Deny cleanup authority and assert blocked/escalated status rather than false success. Restore authority through the operator and reconcile. Original failed/not-run criteria remain unchanged after compensation. Pin expiry clock, barriers, retry and scheduler/manual deadlines in S01; do not use elapsed time alone as cleanup evidence.

## Acceptance record

For every EC and child AC retain compatible source/requirements/code/image/policy/schema/target revisions, scenario/test selector or versioned manual procedure, every attempt, expected/actual independent observations, pass/fail/blocked/not-run and cleanup. Distinguish observed source facts, synthetic fixtures, inferred mappings and independently attributed assessment. An absent fixture or unknown cost is not a pass or zero. Owner approval, implementation merge, image publication, rollout, live acceptance and cleanup are separate states. The existing #7295 gate, #8276 live deferral and #8375 V13 handoff remain unchanged by this procedure.

## Optional module acceptance

Run the [optional deployment procedure](optional-deployment.md#verification-procedure) for S02 AC-05, S10 AC-04 and S11 AC-04, alongside the strengthened S01/S03/S07/S08/S09/S12 scenarios. Existing full POC and security/IAM criteria remain mandatory when claiming epic completion; connector-only mode proves independent adopter use. The documentation validator now reads 44 ACs and 44 scenarios from story-contracts.json without renumbering the original 41 pairs. Default-off, independent infrastructure, direct-call enforcement and disable/removal tests are planned implementation work, not executed by these documentation checks.
