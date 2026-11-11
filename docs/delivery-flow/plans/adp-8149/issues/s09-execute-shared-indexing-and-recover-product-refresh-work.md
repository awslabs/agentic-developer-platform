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

## Impact analysis

Stale or duplicate work can consume budget, misreport freshness and resurrect revoked content. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/gateway/src/knowledge/dispatch.py`, `modules/agent-context/images/ingestion/queue-refresh.py`, `modules/agent-context/images/ingestion/sqs-worker.py`, `modules/agent-context/images/ingestion/stage_tracker.py`.

1. Resolve S14 configuration plus current Product/source/attempt grants in Gateway control operations. Extend the actual queue-refresh.py -> internal refresh route -> dispatch_ingestion -> sqs-worker path; do not rely on the legacy refresh-repos.py loop. Reuse index_runs/index_run_stages and the existing publication uncertainty semantics.

2. Create one pinned source snapshot per eligible attempt and share it across compatible S2/S6 stages. Work identity includes binding generation, source hash/revision, configuration revision and producer/version. A signature-preserving body edit invalidates dependent explanations; stage/commit skip alone is insufficient.

3. Persist stage checkpoints/artifact manifests under the existing asset/attempt S3 grant and S1 admission state. S1 supplies exact-version checkpoint reads; S9 authorizes compatible prior-attempt references, verifies receipts and restores completed work without widening prefix grants. Late attempts cannot publish over a current generation; concurrent/replayed events do not duplicate accepted publications.

4. Expose per-source/capability queued/running/partial/complete/failed/disabled state and analyzed revision through existing status APIs, separately from configured readiness. Optional stage failure permits independent eligible stages. Honor saved compute/model/concurrency limits, retain actionable error/retry state, and stop affected work when a grant changes.

5. Refresh disable stops future scheduling. Connection loss blocks new ingestion but retains membership-governed imported reads; Context-entry removal/caller or L5 read revocation invalidates affected reads. Retries are indexing/publication retries and never resubmit an L5 execution.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Gateway scheduling<br>`modules/gateway/src/` |  | `knowledge/dispatch.py`<br>`knowledge/product_sources.py`<br>`internal/ingestion_control_routes.py`<br>`internal/ingestion_refresh_routes.py`<br>`knowledge/ingestion_storage.py` |
| Worker stages and recovery<br>`modules/agent-context/images/ingestion/` | `capability_plan.py`<br>`refresh_state.py` | `ingest-repo.py`<br>`sqs-worker.py`<br>`queue-refresh.py`<br>`stage_tracker.py` |
| Validation<br>`modules/` | `agent-context/tests/integration/test_product_context_refresh.py` | `agent-context/tests/unit/test_product_ingestion.py`<br>`gateway/tests/knowledge/test_product_sources_postgres.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_context_refresh.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S9 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
