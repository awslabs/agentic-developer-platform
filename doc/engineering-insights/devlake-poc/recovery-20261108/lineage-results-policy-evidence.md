## The problem in plain terms

Working result, source-policy and provider integrations are waiting behind a shared lineage service that does not yet exist. Repeated development attempts cannot complete that dependency within this code story.

**The fix in one line:** Deliver the implemented result and provider evidence paths while keeping missing lineage acceptance explicitly unfulfilled.

## Description

Bounded code recovery for [#9728](https://github.com/aws-e/adp/issues/9728), under [#8887](https://github.com/aws-e/adp/issues/8887). Completion means reviewed, merged implementation. The requesting Codex coordinator owns integration and recovery; native review/merge verifies the submitted revision. Existing operations and acceptance owners #8894/#9111/#9112 own the live campaign.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered project of #8887; private reference retained by coordinator |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Existing DevLake POC mappings; unresolved catalog IDs remain coordinator-owned |
| Feature IDs | Existing POC only |

**Requirement revision, 11 November:** AC-01 and AC-03 now describe the bounded code contribution below. The prior requirement that all nine S05/S06/S13 live paths exist before this code merge is superseded. The original POC criteria are unchanged: all 44 original plus five S14 criteria remain required. No previous test or merge automatically accepts this revised code story. Details and retained owners: [recovery decision](../recovery-20261111.md).

## Impact analysis

The existing protected native-source workflow collects S06 result projections and S13 policy observations; existing provider proof feeds both campaign phases. Remove the unavailable S05 live-source dispatch. Existing offline S05 checks remain; S05 live pass claims continue to fail. Private inputs, unavailable readers and failed restoration remain explicit errors. No new framework, service, store, per-criterion workflow, dashboard or cloud/provider mutation belongs here.

Use the existing budget. Preserve attempts, checkpoints and passed nodes. Reuse the saved developer branch rather than reimplementing providers or restarting an unchanged blocked task.

## Design

Reuse `result_criterion_source.py`, `served_result_source.py`, the existing S3 publication reader, native API/CLI result routes, provider proof and protected artifact reader. Bind source, definition, dispatch and requirement revisions separately. Current source authorization must be checked after unlink and after restoration on the same selected binding; changing the reader alone is not a revocation test. Both pilot and closure consumers compare observations against independent expected outcomes and refuse plausible wrong results.

Retain `S14-AC-05` integration: complete, missing and stale seven-provider proof must be checked against the selected source revision. Reuse merged provider code; this story adds no provider implementation.

S05 retains its original offline capture and exact-chain selectors. Remove the always-failing proposed live reader and its dispatch route. Do not expose a fictional endpoint, advertise a live producer, or accept a supplied lineage pass. The unchanged criterion mapping and its inventory retain the missing S05 integration.

| Prerequisite | Status and owner | Blocks |
|---|---|---|
| #9727 shared consumer revision | Merged; reused by this branch | Already satisfied for code |
| #8374 shared durable admission/current-authority reader | Unimplemented; coordinator and owning Insights work | Integrated S05 acceptance, not this revised code merge |
| #8373 catalog provenance | Unimplemented; owning Product/Insights work | Its dependent shared admission path |
| Native sources, sessions, optional installation and finalizer | Coordinator-owned, separately verified | Live campaign |

Changes stay in existing POC source/consumer modules and affected tests, the two existing protected source workflows, and `doc/engineering-insights/` recovery documentation. Gateway product behavior is reused. Original acceptance and scenario IDs, tenant/project/cell boundaries and default-off modes remain.

## Deployment

No deployment in this story. Merge contributes code and does not establish live acceptance. Keep IAM-only PostgreSQL/TLS, optional infrastructure and existing source/data/deletion gates. #9729/#9730 continue their bounded code work after this reviewed merge; neither inherits the shared-lineage service implementation. #9437/#8894 retain integrated readiness, including unresolved S05.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Drive S06/S13 producers through controlled publication, API/CLI and current-source transports; pass their protected receipts through pilot and closure. Exercise S14-AC-05 complete/current provider proof. | Executable existing-source paths match independent projections and policy outcomes in both phases. | Affected S06/S13/provider/consumer tests; pre-merge developer and reviewer |
| AC-02 | Supply wrong revisions, foreign results, stale/revoked sources, incomplete providers and an S05 live pass claim without its producer. | Wrong results and unsupported live claims are refused; existing S05 artifact/attempt negatives remain covered. | Existing scenario tests plus consumer regressions; pre-merge developer and reviewer |
| AC-03 | Reconcile inventory and review the PR's code/live evidence table. | All original 49 criteria remain; S05 has no claimed live producer or pass. Reviewed implementation is merged; original live obligations stay open. | Inventory tests, unchanged mapping, PR checks and merge; coordinator/reviewer |

Scenario mapping (original source IDs are retained in the acceptance mapping):

| Scenario | Local AC | Case contract and controls | Verification / existing test / state |
|---|---|---|---|
| S06/S13 original scenarios | AC-01, AC-02 | Given pinned publication and scoped reader fixtures; when actual producers feed both consumers; then independently specified projections and policy decisions match, and changed/foreign/revoked inputs fail. Fixed revisions, clocks and isolated transport doubles. | automatic-integration; `test_s06.py::test_protected_projection_producer_reads_publication_api_and_cli_for_both_consumers` and `test_s13.py::test_protected_current_policy_producer_reads_live_shape_for_both_consumers`; implemented |
| S14-AC-05 / SCN-05 | AC-01, AC-02 | Given all seven selected provider fixtures; when protected proof is consumed in pilot and closure; then complete/current proof qualifies and missing/stale proof fails. Pinned source/selection and separate receipt references. | automatic-integration; `test_provider_fixture_source.py` supplement scenarios; implemented |
| S05 original scenarios | AC-02, AC-03 | Given no implemented admission reader; when a supplied live pass reaches either consumer or S05 is requested from native CLI; then it is rejected and CLI writes no observation. Offline lineage selectors remain. | automatic-integration; `test_s07.py` unsupported-lineage regressions and existing `test_s05.py`; implemented |
| Coverage and handoff | AC-03 | Given the tested PR head; coordinator/reviewer compares inventory to unchanged 49-criterion mapping and verifies checks/merge; missing live acceptance remains open. | manual PR review plus `test_criterion_inventory.py`; manual/implemented |

These controlled scenarios prove code behavior only. The original live scenario IDs and owners remain in the unchanged acceptance mapping.

Run affected `modules/insights/tests/devlake_poc` checks and required DevLake POC CI; run provider/Gateway checks when their code is affected. Use `Refs #9437` and `Refs #9728` until native recovery verifies code completion. Never auto-close the original live acceptance issues from this merge.
