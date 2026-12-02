## The problem in plain terms

Registered Product ingestion currently clones and embeds only. Per-engine jobs could duplicate snapshots, lose incremental state or publish stale output after retry.

**The fix in one line:** Execute selected capabilities from one configuration revision with shared snapshots, durable progress and source-specific recovery.

## Description

- **Delivery owner:** S9 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Existing queue/refresh/worker integration, versioned stage work identities, checkpoints, bounded scheduling and recovery.
- **Out of scope:** Configuration authoring, extraction algorithms, guide-generation semantics, new orchestration services and new L5 assessments.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789, https://github.com/aws-e/adp/issues/9791. Contributes EC-03, EC-07, EC-05.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F003, MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — existing queue/stage executor plus bounded receiver and recovery; algorithms remain S2/S6.

## Impact analysis

Stale or duplicate work can consume budget, misreport freshness and resurrect revoked content. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/src/knowledge/dispatch.py`, `modules/agent-context/images/ingestion/queue-refresh.py`, `modules/agent-context/images/ingestion/sqs-worker.py`, `modules/agent-context/images/ingestion/stage_tracker.py`.

Extend queue-refresh.py -> internal refresh -> dispatch_ingestion -> sqs-worker, not legacy refresh-repos. Resolve S14 config and current grants, materialize one source snapshot, call producers with snapshot/config/version/budget/checkpoint refs, and retain index_runs/stages as progress authority. Test deterministic contract producers first; S2/S6 integrate real adapters later.

Work identity includes binding generation, source hash, producer and config revision. S1 admits exact versioned checkpoints; resume validates compatibility/current authority, reuses receipts and rejects late-generation publication. Optional stage failures do not stop independent work. Body-only changes invalidate dependent prose. Disable stops new scheduling; disconnection preserves authorized imports; removal/read revocation invalidates reads. Never retry an L5 assessment.

Implement proposed versioned POST/GET .../index-requests and its frozen Product/Project/profile/config/source contract from S1, reusing Product operations and per-source runs. Acknowledgement is 202 plus operation/status refs; replay returns original receipt; conflicts 409. Independently authorized GET returns frozen revisions and per-source states. #8266 owns the separate Profile facade, which stays deferred until this receiver is qualified. Package shared wire types into ingestion and add its build-selector coverage if imported; do not invent a new service.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s9`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Send duplicate events through the real scheduler/worker with deterministic contract producers; W1 later substitutes S2/S6 producers. | One materialized compatible snapshot is shared; each accepted producer work identity has one current publication; run status records all required stages. | Assertions | Pre-merge / S9; live / S12 |
| AC-02 | Given scoped fixture, when: Kill the worker after checkpoint/publication, then redeliver; also deliver a late attempt after a newer refresh. | Completed compatible work and original receipts are reused; current generation never regresses; recovery has an observable deadline and durable outcome. | Assertions | Pre-merge / S9; live / S12 |
| AC-03 | Given scoped fixture, when: Change only a function body and then the engine/configuration revision using contract producer fixtures; repeat with real producers in W1. | Dependent explanation work refreshes for both changes; unchanged compatible work is reusable; analyzed source and producer versions remain visible. | Assertions | Pre-merge / S9; live / S12 |
| AC-04 | Given scoped fixture, when: Fail an optional stage, disconnect one source, remove another Context entry and disable refresh for a third while independent work remains eligible. | Independent work continues; removed entries are unreadable, disconnected retained imports keep membership-based reads, disabled work is not rescheduled, and no L5 assessment runs. | Assertions | Pre-merge / S9; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_refresh.py::test_shared_snapshot_and_deduplicated_work` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_refresh.py::test_worker_loss_and_late_attempt` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_refresh.py::test_body_only_and_configuration_invalidation` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_refresh.py::test_partial_failure_revocation_and_disable` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_context_refresh.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S9 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
