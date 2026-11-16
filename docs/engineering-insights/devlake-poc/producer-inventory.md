# Pilot acceptance producer inventory

The frozen [acceptance mapping](delivery-flow/acceptance-mapping.json) retains 41 original pilot criteria, three original S08 closure criteria, and five separate S14 supplementary criteria. A source measurement is **not** a scenario assertion: `verify_campaign.pilot_document` consumes exact pinned criterion receipts, not the measurement objects listed here. This inventory identifies executable starting points and explicitly records the missing adapters; it does not report live acceptance. The executable `criterion_inventory` reports missing producer, independent oracle and consumer links for every pilot and closure row. It separately pins the existing S07 operating-workload path as **partial**: selected Pod samples and a terminal observation cannot satisfy its missing whole-attempt resource or billed-cost links. The approved source workflow, revision, run and attempt must remain distinct from a fixture's invocation.

## Foundation handoff (Refs #9723, Refs #9437)

The replacement foundation integrates the existing campaign paths, not the missing
criterion producers. `criterion_inventory.py` reads the pinned mapping and retains
each original acceptance ID, `scenario_id`, and missing producer, oracle and consumer
link. This is a **code-only** inventory; successful isolated tests do not establish
a protected run, deployment or live criterion result. Live evidence is `not-run`.
The launch gate refuses the current incomplete producer inventory before authority
publication, fixture effects and the timed window; expiry/failure cleanup stays
independent of a successful pilot.

| Inventory partition | Explicit criterion IDs and current code coverage |
|---|---|
| Original pilot: 8/41 implemented paths | S01-AC-01, S01-AC-03, S07-AC-01, S09-AC-01, S09-AC-02, S12-AC-01, S12-AC-02, S12-AC-03. These are executable chains, not live passes. |
| Original pilot: 33/41 missing paths | S01-AC-02, S02-AC-01, S02-AC-02, S02-AC-03, S02-AC-04, S02-AC-05, S03-AC-01, S03-AC-02, S03-AC-03, S04-AC-01, S04-AC-02, S04-AC-03, S05-AC-01, S05-AC-02, S05-AC-03, S06-AC-01, S06-AC-02, S06-AC-03, S07-AC-02, S07-AC-03, S07-AC-04, S09-AC-03, S10-AC-01, S10-AC-02, S10-AC-03, S10-AC-04, S11-AC-01, S11-AC-02, S11-AC-03, S11-AC-04, S13-AC-01, S13-AC-02, S13-AC-03. |
| Three additional original closure gaps | S08-AC-01, S08-AC-02, S08-AC-03. Original closure is 8/44 implemented and 36/44 missing. |
| Separate S14 supplements | S14-AC-01, S14-AC-02, S14-AC-03, S14-AC-04, S14-AC-05 remain missing. The checked-in mapping has 46 pilot and 49 closure rows in all: 38 and 41 missing, respectively. |

The exact per-row missing links are reported by `criterion_inventory.py` in
`criteria[].missing_pilot_links` and `criteria[].missing_closure_links`; no absent
link is silently counted as a pass. The original scenario references remain in
the checked-in acceptance mapping. Follow-up source integrations and live
qualification belong to their successor issues; optional connector installation
is separately owned by #9726.

| Foundation criterion | Code evidence / reproducible local check | Limit of the evidence |
|---|---|---|
| AC-01 | `test_s07.py`, `test_checkpoint_store.py`, `test_closure_campaign.py`, `test_closure_authority.py` and Gateway completion tests exercise protected pins, sealed restoration and campaign readback. | Fixed identities and isolated transports only; provider and live source readiness remain unverified. |
| AC-02 | `test_criterion_inventory.py`, `test_s07.py` and `test_campaign_cleanup.py` exercise launch refusals, wrong source and tenant bindings, corrupt replay and independent cleanup. | Current missing producers prevent a live launch; a synthetic qualifying fixture cannot prove live acceptance. |
| AC-03 | `criterion_inventory.py`, `test_criterion_inventory.py` and the required DevLake POC, provider and Gateway checks validate the mapping and integrated code. | A reviewed, passing ready PR and merge are separate from local checks; deployment and live results remain unverified. |

| Pilot criteria | Existing readback or executor | Independent oracle still required before a `pass` receipt |
|---|---|---|
| S01-AC-01 | `measurement_plan_source --criterion-id S01-AC-01` reads native acceptance and private readiness records; `evaluation_contract` validates the frozen documents | Records the accepted evaluation contract, not live readiness. Unknown and blocked readiness entries remain explicit; a current issue body or an approval boolean cannot replace native acceptance. |
| S01-AC-02 | `provider_fixture_source` connects `provider_profile_source.collect_campaign` to a protected per-row artifact and the pilot/closure readers | This partial source always returns `not-run`: baseline GitHub/Jira resource identity, shared connection, binding and Profile readback do not establish the complete native-field comparison or auth/capability contract. Expanded provider fixtures remain separate. |
| S01-AC-03 | `measurement_plan_source` reads the native accepted-plan binding and current requirement; `measurement_plan` validates the pinned definition | The protected source and consumer require the same approved document, campaign, requirement revision and original pilot. Native acceptance must precede the pilot workflow. This qualifies measurement definitions only, not resource readings, billing or the live soak. |
| S02-AC-01..05 | `infrastructure_source.collect` (active/finalized), `native_source.collect` | Install/readback, isolated cell, restart, renewable IAM/TLS and optional-mode/finalizer scenarios against protected fixtures. |
| S03-AC-01..03 | `provider_profile_source.collect`, collector worker | Pinned backfill, normalization and replay against independently retained native records. |
| S04-AC-01..03 | `infrastructure_source.lineage`; the mapped `test_s04.py` selectors exercise offline admission, privacy and replay contracts | Admission/scope, private gap handling and durable replay from source-owned snapshots. Missing selectors must fail preflight rather than count as not-run success. |
| S05-AC-01..03 | `criterion_producers.requirements_snapshot`, `evidence_chain` | Requirements change, selected CI attempt and missing-result oracles from immutable native snapshots. |
| S06-AC-01..03 | `infrastructure_source.lineage`, results reader | Authenticated API/CLI output, exact cutoff and publication-boundary comparisons. |
| S07-AC-01..04 | `resume_campaign`, `native_source.collect`, `native_recovery.observe`; independent Product and dedicated cell-database readback records job creation, latest admitted attempt start and completion, logical payload totals and a baseline-to-window physical database-size delta | The read-only cell observer requires SELECT on its sealed schema receipt; a baseline after Product job creation is rejected before sealing a batch. A configured, immutable baseline and independently read current size can feed storage bounds; this has only controlled transport tests, not live proof. Selected Job and Pod limits accompany durable samples, and a separate terminal Pod readback must match the Product attempt, original container, successful exit and window before the batch seals. These readings are configured allocation ceilings and bounded samples, not measured whole-attempt peaks or billed usage. A missing or too-short attempt cannot earn a resource pass. Whole-attempt worker resource and billed-cost readers, the qualified aggregate and live 20-update/48-hour freshness, full recovery, upgrade/rollback and cross-scope isolation oracles remain. Offline scenario contracts do not replace live tests. |
| S09-AC-01..03 | `s09_build_source` runs two pinned, separately inspected clean API/worker builds for AC-01. The protected publication phase in `infrastructure_source` reads the publisher receipts, independent OCI contents and finalizer ledger for AC-02; `infrastructure_source.finalized_cleanup` and the artifact finalizer cover distinct cleanup observations. | AC-01 and AC-02 have pinned source, oracle, artifact reader and pilot/closure consumer contracts; neither has been observed on the protected runner. AC-02 passes only with matched pre-publication and post-publication ledger readbacks, not a manifest-only receipt. AC-03 failed-build retry/absence-or-hold proof still needs a qualified criterion source. |
| S10-AC-01..04 | `provider_profile_source.collect`, connector gateway | Real connection reuse, credential lifecycle, bounded discovery and deployment gate. Shared Jira board pages require the provider board location to match the selected project ID and key; absent or conflicting location refuses the page. The pinned GitHub namespace is the numeric owner ID saved by Product, not the owner's mutable login; independent repository readback must include the matching owner ID. Provider capability and live shape are not yet verified. |
| S11-AC-01..04 | `provider_profile_source.collect`, Profile gateway; `test_devlake_enrichment.py` provides live-only scenario selectors | Setup, concurrent refresh conflicts, denial/resume and optional source choices. Existing selectors require protected fixtures and are not connected to per-criterion source artifacts. |
| S12-AC-01..03 | `infrastructure_source.lineage`, connector policy | Context authority, policy realm and revocation replay against served bytes. |
| S13-AC-01..03 | `infrastructure_source.lineage`, results reader | Source policy reads, live revocation and scope-boundary final responses. |

The pinned gap inventory separately records the S01-AC-01 evaluation contract, S01-AC-03 measurement definition, S09-AC-01 build and S09-AC-02 publication source, oracle, artifact reader and pilot/closure consumer contracts. Their named files must match the checked-in source revision before a contract is reported. Controlled doubles exercise these paths; real protected-runner observations remain unverified. The current inventory retains 33 missing original pilot chains, all three additional S08 closure gaps and five separate missing S14 supplements; the 8 original implemented chains do not prove live acceptance.

## Shared database preservation during cleanup

`shared_state_source` observes sequences owned by the selected tables or referenced
by their column defaults, in addition to table data, definitions and authorization.
The independent reader requires `SELECT` on each sequence; `USAGE` alone cannot
read its complete state. The source does not grant access or advance sequences.
A bounded catalog lookup selects the sequences, and safely quoted reads capture
their actual `last_value` and `is_called`, checking the catalog selection again.
Native readback hashes that state with settings, ownership, grants and dependencies.
Resets, including changes between two uncalled values, remain failures through
protected cleanup receipts and the pinned closure consumer.

New baselines require complete, bounded sequence observations. Missing permission or
readback remains unavailable and never stops cleanup itself. Existing checkpoints
without sequence observations, or with the older `shared-table-sequences/1` hash,
remain valid but incomplete: resuming cannot invent a baseline after deletion.
New baselines require `shared-table-sequences/2`; the older hash omitted the actual
value when a sequence was uncalled. This scoped preservation check does not
establish full S08 cleanup qualification or reduce the missing criterion counts above.

Run the source and closure regression suites with the repository's Python schema
dependencies plus `pgserver==0.1.4` and `psycopg[binary]==3.3.6` for isolated native
PostgreSQL checks:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_shared_state_source modules.insights.tests.devlake_poc.test_closure_campaign -q
```

## Baseline provider fixtures

The S10 execution prerequisite adds protected
`GET /v1/products/{product_id}/projects/{project_id}/operations/{operation_id}/execution`
readback for the actual admitted Go page and its separately recorded broker
read. It reuses operation ownership and current source authorization; an optional
`attempt_id` query must match every retained page. Evidence is unavailable after
operation expiry, revocation, module disable or consumer change. It follows the
existing operation's storage/deletion lifecycle, with at most five pages and
128 KiB of execution evidence. Exceeding a limit removes the proof, without
claiming that a truncated trace is complete or preventing source discovery.

The binary embeds the existing source manifest. Its runtime executable and
manifest hashes are compared with the same immutable OCI contents inspected for
publication, and the image digest must match the campaign's connector pin.
This is content attribution, not a new attestation service. The successful
Jenkins broker action stores a native-response digest; no credential, provider
URL, header or native response body is retained in that trace.

`provider_fixture_source --criterion-id S10-AC-01` consumes the existing owned
operation using private `gateway` configuration (`profile_url`, `authorization`,
tenant/product/project/operation/binding IDs), a separate read-only `jenkins`
observer (`url`, `authorization`, `full_name`, `namespace`), and the accepted
`image` (`layout`, `image_digest`). The existing `source_revision` and
`allowed_hosts` fields still apply. The OCI layout must contain the independently
retained bytes of that exact image. Native job, binding, operation and execution
readbacks must remain unchanged across the bounded observation.

This producer always emits **not-run** for S10-AC-01. It proves the bounded
Jenkins execution prerequisite only. The frozen two-provider oracle remains
unchanged; GitHub/Jira served discovery currently projects native broker results
and still needs its required extracted-function integration. Full two-provider
production wiring and live qualification remain code/setup work. Controlled
tests cannot close the original criterion. Campaign workflow selection and
private source binding remain coordinator integration work.

The protected `devlake-poc-provider-fixture-source.yml` workflow checks out the
selected merged source and publishes `devlake-s01-ac02-{run_id}-{run_attempt}`.
Its private `ADP_DEVLAKE_PROVIDER_FIXTURE_CONFIG` JSON uses the existing
`provider_profile_source.collect_campaign` configuration: selected GitHub native
repository, Product-shared Jira connection and board, and scoped Profile/binding
readers. It does not add a Jira auth mode or a credential store. The source reads
each native selection and its Profile binding twice and publishes only sanitized
snapshot hashes, the Profile revision and campaign revision/run pins.

Both criterion consumers require the matching protected workflow, pinned artifact
digest and matching inner/outer campaign pins. The receipt preserves the missing
native-field, full auth/capability and expanded-provider coverage as `not-run`;
neither a successful source job nor baseline compatibility earns S01-AC-02. The
inventory records this partial path without reducing its missing-row counts.
Run the controlled source CLI, artifact reader and closure CLI regression with:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_provider_fixture_source -q
```

These tests use native transport doubles, not live providers. Complete criterion
producers and verified campaign admission remain unfinished; the separate S14
owner supplies expanded-provider implementations.

## Accepted evaluation contract

The optional native plan binding `devlake_evaluation_contract` uses the same
campaign, source revision, document digest and S01 requirement revision fields as
the separate measurement binding. Each binding participates in the accepted plan
hash; absent bindings preserve existing plan hashes and do not authorize a source.

The `devlake-evaluation-contract/1` document contains a positive integer `version`,
`contracts` with the SHA-256 digests of the complete evaluation contract,
architecture, optional deployment contract, readiness guide, pilot bounds and
field map, and `readiness` keyed by every `private_binding_fields` entry in the
pilot contract. Each readiness entry has `state` (`recorded`, `unverified` or
`blocked`) and `record_sha256`. A recorded entry is documentation, not a live pass.

The private source configuration adds `readiness_records`, mapping those fields
to absolute, owner-readable-only JSON files. Each file contains `field`, the same
`state`, and a nonempty `details` object holding the private record. The source
checks its canonical JSON digest against native acceptance before publishing.
Private details, paths and credentials are not included in the receipt. Only
contract digests, readiness states and record digests are exposed.

The protected evaluation-contract workflow runs the shared source entry point
with `--criterion-id S01-AC-01`; its artifact is distinct from S01-AC-03. The
consumer requires the pinned workflow and accepted definition, preserving
fail/skipped/not-run outcomes. Controlled source-to-artifact-to-closure tests
include private receipt restart without qualifying the other missing criteria:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_evaluation_contract_source -q
```

The coordinator supplies the accepted live binding and private records after code
review. This source does not verify live IAM/TLS, headroom, provider fixtures or
cleanup, and it does not enable aggregate campaign admission.

## Accepted measurement definitions

The optional native plan field `devlake_measurement_plan` binds `campaign_id`,
the original pilot's `source_revision`, `document_sha256` and the S01
`requirement_revision`. Every accepted S01 node must name the same repository
and requirement revision. The binding is included in the native plan hash;
omitting it preserves existing plan serialization and hashes. It grants no
collection, deployment or completion authority.

The definition is a `devlake-measurement-plan/1` document with a positive integer
`version`, a `contracts` object containing `measurement_plan` and `pilot_bounds`
SHA-256 digests of the exact `measurement-plan.md` and `pilot-contract.json` bytes,
the seven existing campaign `limits`, the `metrics` and
`reconciliation` definitions exported by `measurement_plan.py`, and
`missing_input: unavailable`. The formulas specify nearest-rank p95 over the
complete frozen update population, all-query distributions, whole-attempt worker
peaks, per-cell physical storage deltas and the campaign estimate versus
attributable bill. The complete pinned measurement contract retains native coverage,
Profile reuse, clock-skew and missing-input rules; the metric summary cannot replace
it. Selected resource and budget limits may only lower the existing pilot caps.
`document_sha256` hashes UTF-8 JSON with sorted keys, compact
separators and no non-finite numbers. A local approval boolean is not accepted.

The private campaign manifest selects `measurement_plan.document_sha256`,
`accepted_plan_hash`, `accepted_plan_version` and `flow_id_sha256`, and retains
the S01 body digest in `requirements`. The protected source workflow takes the
private manifest and definition paths. Its
`ADP_DEVLAKE_MEASUREMENT_PLAN_CONFIG` environment secret contains the existing
Gateway reader configuration under `gateway`: `url`, `allowed_hosts`,
`authorization`, `flow_id` and the accepting `decision_id`. The source uses the
existing plan-approver read permission, confirms the native plan and original
pilot workflow twice, and checks the current S01 requirement independently.
Its artifact contains definitions and hashed provenance, not bearer credentials
or requirement bodies. Superseded approvals, late acceptance, changed document
digests and foreign requirements are refused.

Controlled producer-to-artifact-to-closure and private restart tests run with:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_measurement_plan_source -q
```

Passing this definition criterion cannot admit a campaign by itself. Whole-attempt
resources, attributable billing, the remaining criterion producers and full
closure qualification are still required; aggregate admission remains fail-closed.

The protected Profile probe can reuse the selected Product-shared Jira connection by setting `providers.jira.connection_id` to the saved connection reference and `providers.jira.namespace` to the selected site ID. Its existing `gateway.profile_url`, Product/Project IDs and short-lived, independently authorized observer bearer access identify the read scope; it reads `jira-context/connections` and up to five `resources?kind=boards` pages through the existing adapter. It does not send a personal OAuth token to Jira REST or grant the observer campaign-job authority. The board selection, gateway binding and Profile provenance must agree; fresh adapter timestamps are allowed on confirmation, but changed board contents are not. The emitted digest describes stable observed board-page data, not a criterion verdict. Live connection and observer capabilities remain unverified.

The separate S10 Product observer also requires each board page to name the supported Jira adapter operation and carry a positive retrieval timestamp. It refuses duplicate connection identities and board URLs with non-HTTPS schemes, embedded credentials, nonstandard ports, queries or fragments. These checks establish the identity of the observed page and selected board, not successful execution of the four live S10 fixtures; those authenticated producer ports are still missing.

At this checkout, all 39 mapped automatic selectors have top-level functions in their named files; the local gap inventory verifies all 39 automatic selector files and non-placeholder, non-skipped top-level functions against their pinned checkout before reporting the 28 offline ones as executable contracts. None is a live oracle. S10's four live-gated selectors require authenticated provider ports and independent observations; those ports are not yet supplied, so a mapped name is not an S10 pass. The S08 closure selector now exercises a controlled offline finalizer interruption and altered-receipt refusal; it does not prove live absence or retention. This is a local source inventory, not the pinned campaign revision. S02's existing offline runners expressly leave live isolation, restart, IAM and cleanup outcomes not-run or unimplemented; wrapping those runners as passing mapped selectors would not satisfy the criterion. The immutable-commit producer must continue to refuse a missing selector, and a corrected mapping requires a new accepted-plan binding to its exact digest and source revision before starting.

Every row needs an executable scenario adapter emitting `pass`, `fail` or `not-run` from separately observed expected/actual results, then a protected source artifact read by `source_reader.approved_reader` and `verify_campaign.pilot_document`. Missing adapters must fail preflight; an offline unit test or a raw digest is not a pilot pass. The S08 closure criteria require separate source and delivery artifacts, never the pilot's own final verdict. The mapped `test_s08.py::test_cleanup_resume` selector checks only a controlled offline fixture, not an independent protected cleanup receipt.

Native proof inputs currently available: the GitHub requirements producer checks each selected issue body against the immutable body digest bound to its accepted-plan stages; it publishes only a digest and count, not owner identities. A separate immutable-commit read checks the original 44-row AC/SCN mapping against the source revision and digest bound to that plan and the protected manifest. It reads all named automatic selector files at that commit, refusing missing functions, and returns a digest of the selector inventory, **not** proof of scenario execution. The Profile producer validates two healthy selections, accepted provenance and scope, returning only hashes and a revision. The native flow source reads up to 1,000 tenant-scoped execution rows with complete pages and a consistency reread for multiple pages, plus the `USAGE_READ` human-decision ledger for the manifest's planned start through workflow cutoff. It refuses truncated or changing action and decision inventories and returns only counts and digests; the gateway omits actor identities, roles and reasons. It separately hashes every claimed native success without independent provider verification, even when a local receipt makes the unresolved-action count zero; no action identity or receipt is published by this measurement. A GitHub run reference without independent correlation stays unresolved. The independent authority and fixture-recovery readbacks bind their own run/attempts. **Still missing:** authenticated S10 live fixture ports, a complete cross-service inventory of interventions and unresolved operations beyond one orchestration flow, a separately consumable Profile scenario, and per-criterion live oracles. The checked-in mapping still needs accepted source-revision pins; an accepted inventory digest alone does not prove that live selectors ran. Do not synthesize `requirements_snapshot_matches`, `live_profile_contract_verified`, `human_interventions` or `unresolved_operations` from configured flags; these fields must be derived from the bound observations before publication.

The checkpoint source also recomputes freshness and operating bounds from the frozen updates, original private observation batches and approved limits; it refuses changed report totals or pins. Its output includes status, bounded freshness aggregates and measurement digests without update IDs or cost details. This remains an **offline** source measurement: a passing aggregate is not an independent source/API timestamp ledger, billing proof or an S07 criterion pass.

The bounded flow-specific human-decision ledger is read twice after the selected window has ended. A changed response or digest refuses the source measurement; two matching reads still do not inventory interventions in other flows or services.

The closure evaluator now consumes its native snapshot rather than merely attaching
it. It compares the accepted requirement and mapping digests, checks current job
authority and evaluates the measured human-decision count. A nonzero count is a
failed native predicate: the closure CLI returns exit 3 and preserves the failure
through private publication and restart, even when no individual criterion failed.
Missing authority or operation readback remains incomplete, not passed.

The bounded operation inventory excludes only the exact current closure dispatch
already bound to that job, so it does not wait for its own verdict. Other prepared,
dispatched or unknown actions remain unresolved. Native successes without independent
provider confirmation remain unverified; settled native failures are counted
separately and do not become successful criterion observations. For earlier attempts
of the same closure dispatch, the source reads each exact GitHub run attempt twice,
checking the workflow, repository, dispatch revision, correlation and observation
window. Matching terminal attempts confirm dispatch completion, not workflow success:
the native dispatch status records acknowledgement. Failed workflow attempts remain
in a separate count without incorrectly blocking a repaired retry. Pending attempts and
other unverified operations remain incomplete. It never waits for the current
attempt's verdict or promotes these observations to criterion passes. The receipt exposes
counts and hashes, not action identities or provider references.

The same reader now reconciles dispatch actions for the separately pinned pilot.
It matches the native correlation and source revision, then reads exact provider
attempts rather than treating the latest run response as proof of earlier attempts.
The selected pilot attempt must agree with the successful pilot readback; earlier
terminal failures remain counted, and pending or unbound actions remain unverified.
An action cannot count for both pilot and closure, and duplicate attempts or changed
readback bytes are refused. These checks add operation verification, not a pilot
criterion pass or cleanup proof. Controlled CLI tests retain the combined operation
counts through private publication, lost acknowledgement and fresh-directory restore.

A passing native
predicate evaluation is only a partial result: outstanding criterion producers,
full S08 cleanup and final closure qualification remain unimplemented.

These controlled native-to-CLI and private restart checks run with:

```bash
python3 -m unittest modules.insights.tests.devlake_poc.test_closure_native_source modules.insights.tests.devlake_poc.test_closure_campaign -q
```

The requirements producer rereads each selected issue after collecting the complete snapshot. Changed bytes or a missing confirmation refuse the measurement; matching readbacks are not a per-criterion result or proof that the accepted requirements stayed unchanged throughout a later pilot.

Pinned selector preflight rejects absent top-level scenario functions, obvious placeholder bodies (`pass` or `...`), top-level `raise NotImplementedError` and unconditional `pytest.skip`/`pytest.xfail` statements anywhere in the function; it also rejects unconditional skip and xfail markers, including statically enabled `skipif`. A non-placeholder body does **not** prove the scenario was executed or that its assertions use an independent oracle; the approved run, outcome and source evidence are still required for every criterion.

The Profile producer rereads both provider identities, the Profile document and the binding list before returning its measurement; a changed document or response digest refuses a mixed snapshot. It compares the GitHub account ID (not just its login) and the Jira board's selected project location against private source pins, and takes the connection reference from each binding's saved selection rather than a nonexistent top-level field. Its private Jira source config must name a board with a matching project ID and key. This checks consistency of the selected reads, not Profile availability throughout the pilot or a completed Profile scenario.

The controlled `workload_source` contract admits a single indexed Kubernetes Job only when the private worker configuration selects the same Product job. It independently reads back the Job UID, Pod owner UID, actual container image and a native Product attempt before reading Kubernetes PodMetrics; a bounded resource sample is sealed by exact campaign/window/index with compare-and-readback semantics. These are **samples**, not a whole-attempt maximum or a billed charge. The protected runner admits and reads the selected workload, persists its samples, and includes them in the sealed batch; it has not been exercised with a live Kubernetes connection and secret. Terminal Pod timestamps have native second precision, so the reader and batch compare their one-second interval with Product's higher-precision completion time; the retained timestamp is not treated as an exact instant. Missing samples, attribution, whole-attempt coverage, or costs stay unavailable; this inventory still lists S07 as missing a qualified pass path. The coordinator owns the private kubeconfig, worker configuration Secret and approved Product job binding after review; no cluster was contacted for these tests.

Selected Cost Explorer tagged daily USD readback is pinned to the billing role,
connection, UTC period and final immutable campaign chain. It is not a fully attributable
campaign bill or an accepted estimate, so the operating bounds consumer stays
unavailable. UTC days must be finished before the provider can supply actual
daily cost; most four-hour windows cannot acquire final daily billing before
their 20-minute deadline. Timed batches seal a pinned pending marker and
unavailable cost instead of blocking independent window evidence. A separate
campaign-wide readback anchors an immutable cost receipt to the final
48-hour chain and avoids summing overlapping daily windows. It uses the
existing protected reconciliation phase on a fresh runner within accepted
expiry. This tagged readback still cannot establish an accepted estimate or
fully attributed bill, so operating bounds and acceptance remain unavailable.

The independent collection producer compares the authenticated Product receipt and selected binding revisions with the sealed batch read by a separate database role. It authenticates the Product readback again after SQL; changed bytes or outcome refuse a mixed snapshot. Neither a stable job read nor a sealed manifest is itself an earned criterion pass.
