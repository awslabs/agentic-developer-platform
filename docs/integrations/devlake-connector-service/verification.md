# Verification and acceptance procedure

**Delivery amendment:** [The POC flow](../../delivery-flow/plans/devlake-poc-8887/README.md) uses code-only handoffs and one coordinated release campaign. Its [file plans](../../delivery-flow/plans/devlake-poc-8887/planned-files.md) and [44-pair acceptance map](../../delivery-flow/plans/devlake-poc-8887/acceptance-mapping.json) preserve all original criteria. Implementation checkpoints are not per-story deployment barriers.

This procedure supports the [canonical architecture](architecture.md), not an independent design. **Document validation is not live POC acceptance.** All future selectors in the 13 story designs remain planned; no cloud deployment, provider collection or production implementation is performed by this package.

## Reproduce the documentation checks

Working directory: repository root on `agent/issue-8887` (or the design PR revision). Prerequisites: Python 3, Git and the source commits retained in Git. Upstream inventory checking additionally needs a separate Apache DevLake checkout containing `6502e549f58eb40c40ccbcd39aab9bc8eea6616f`; `UPSTREAM_CHECKOUT` below is its local path, not an environment endpoint. Neither script accesses AWS or modifies application code. The inventory `--check` compares committed TSVs rather than regenerating them.

```bash
python3 docs/integrations/devlake-connector-service/validate_design.py
python3 docs/integrations/devlake-connector-service/audit_inventory.py --check
python3 scripts/check-public-docs.py
git diff --check
```

For the complete upstream/source-link check, set `UPSTREAM_CHECKOUT` to the separate checkout path first:

```bash
python3 docs/integrations/devlake-connector-service/audit_inventory.py --check --upstream-root "$UPSTREAM_CHECKOUT"
python3 docs/integrations/devlake-connector-service/validate_design.py --upstream-root "$UPSTREAM_CHECKOUT"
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

### Review correction procedures

- **R1 / S03 SCN-01/03, S04 SCN-01/03, S07 SCN-02:** independently capture B1 native bytes, links and digests before collection. Block at the sealing transaction and test crashes before and after its commit. Verify incomplete versus sealed state and deny a stale-generation write. During paginated B1 export, run B2 edits/deletes against the workspace; kill/restart export between pages and before/after admission acknowledgement. Compare every B1 item and relationship to the original native oracle, distinguish B2, preserve the pinned mapper, reject conflicting replay, and refuse normal retirement before full manifest acknowledgement. Test staging row/byte ceilings and current-grant revocation without exposing restricted diagnostics. A volatile SQL snapshot is not a passing handoff.
- **R2 / S02 SCN-01/02, S03 SCN-01, S09 SCN-01, S07 SCN-03:** inspect the independently selected raw/tool/domain/dynamic/staging schema closure against the built manifest. Apply migration with the migration role; read back version/guards/grants. Run first and newly admitted scopes as DML-only worker. Remove or incompatibly version a fixture schema through the authorized migration harness: runtime returns migration_required before provider requests/mutation, without fallback. Probe CREATE/ALTER/DROP as worker and independently inspect unchanged schema. Repair through the migrator and repeat collection; include rollback compatibility and missing guard detection.
- **R3 / S01 SCN-01, S09 SCN-02/03, S02 SCN-01/03, S07 SCN-02, S08 SCN-03:** qualify the bootstrap finalizer before artifact publication, then runtime handlers before provisioning. First deny scheduler/ledger/authority and assert zero resource creation. Inject partial installation failure between intent and receipt; separately fail/exhaust retries, abort and expire a pilot before S07. Observe actual scheduled/manual execution, fence new/stale work, interrupt a deletion and resume from protected checkpoints. Compare exact owned-resource absence and foreign-resource/hold preservation. Deny cleanup authority and assert blocked/escalated status rather than false success. Restore authority through the operator and reconcile. Original failed/not-run criteria remain unchanged after compensation. Pin expiry clock, barriers, retry and scheduler/manual deadlines in S01; do not use elapsed time alone as cleanup evidence.

## Acceptance record

For every EC and child AC retain compatible source/requirements/code/image/policy/schema/target revisions, scenario/test selector or versioned manual procedure, every attempt, expected/actual independent observations, pass/fail/blocked/not-run and cleanup. Distinguish observed source facts, synthetic fixtures, inferred mappings and independently attributed assessment. An absent fixture or unknown cost is not a pass or zero. Owner approval, implementation merge, image publication, rollout, live acceptance and cleanup are separate states. The existing #7295 gate, #8276 live deferral and #8375 V13 handoff remain unchanged by this procedure.

## Optional module acceptance

Run the [optional deployment procedure](optional-deployment.md#verification-procedure) for S02 AC-05, S10 AC-04 and S11 AC-04, alongside the strengthened S01/S03/S07/S08/S09/S12 scenarios. Existing full POC and security/IAM criteria remain mandatory when claiming epic completion; connector-only mode proves independent adopter use. The documentation validator now reads 44 ACs and 44 scenarios from story-contracts.json without renumbering the original 41 pairs. Default-off, independent infrastructure, direct-call enforcement and disable/removal tests are planned implementation work, not executed by these documentation checks.
