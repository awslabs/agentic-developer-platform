## The problem in plain terms

Repository extractors and service contributors cannot yet publish one Product-qualified understanding model. Joining records by repository name or reusing global graph artifacts can misattribute evidence or expose another Product's data.

**The fix in one line:** Admit versioned understanding records with qualified identity, traceable evidence and current source authority.

## Description

- **Delivery owner:** S1 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Source snapshots, entities, typed relationships, knowledge items, corrections and admission/read lifecycle; additive storage and shared wire types.
- **Out of scope:** Profile identity ownership, business Contribution records, L5 assessment/publication replacement and parser implementations.
- **Dependencies:** None; start from existing contracts. Contributes EC-01, EC-02, EC-03, EC-05.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027 |
| Feature IDs | MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — two additive relations and bounded admission/correction operations; existing source/run authority is reused.

## Impact analysis

False joins, premature publication or stale authority corrupt every dependent feature. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/src/knowledge/ingestion_authority.py`, `modules/agent-context/alembic/versions/015_product_knowledge.py`, `libs/python/adp-common/src/adp_platform_common/l5_contributions/contract.py`.

Reuse knowledge_assets, index_runs/stages, Product storage/encryption and l5_contribution_records. Add only understanding_publications and typed understanding_records, not a table/framework per noun. S1 owns schema_version=1 snapshot/entity/edge/item/annotation types, exact artifact admission and append-only corrections. Scope/native identity, source hash/revision, producer/version, configuration, origin and evidence spans are required; names never join records.

Gateway knowledge mutations use the existing Context DB dependency; Door readers live under door/understanding, shared wire types under adp-common. New migrations extend the actual head. Validate exact S3 VersionId/digest before atomic visibility; idempotent replay returns the original publication receipt, late attempts cannot replace active generations. Current authority governs every read. Keep disconnected imports distinct from removed entries/L5 invalidation. Restore only server-enumerated compatible prior checkpoints; never widen grants.

POST/GET .../items/{item_id}/corrections uses owner/admin write and current Product read authority, expected record revision (409 conflict), actor/time and preserved originals. S1 also defines the frozen index-request/receipt envelope for S9 and #8266; it does not enable the deferred Profile facade. Two-relation constraints and API fields are fixed in the reviewed contract below.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s1`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Admit two contributors' records for one explicitly mapped entity; also admit the same display name from another repository. | Explicitly mapped records retain independent native revisions; the unrelated same-name record has a different identity; all admitted items resolve their cited object versions. | Assertions | Pre-merge / S1; live / S12 |
| AC-02 | Given scoped fixture, when: Replay an admission, deliver an older attempt after a newer publication, and crash after upload before metadata admission. | Replay returns the same receipt; active revision does not roll back; unadmitted objects are unreadable through Context; recovery admits at most one current publication. | Assertions | Pre-merge / S1; live / S12 |
| AC-03 | Given scoped fixture, when: Remove the Context entry or revoke caller read access; request it from another Product through cached/artifact paths. | No invalidated/private content is released. Separately losing the source connection blocks refresh while retained imports remain membership-governed. | Assertions | Pre-merge / S1; live / S12 |
| AC-04 | Given scoped fixture, when: As Product owner/admin POST a versioned correction, then refresh source evidence and an inferred conflicting claim; repeat with a read-only member/stale revision. | Correction/source history persists; inference cannot overwrite it. Member writes are denied and stale writes return 409; authorized readers can inspect it. | Assertions | Pre-merge / S1; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_understanding_store.py::test_qualified_identity_and_evidence` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_understanding_store.py::test_replay_late_attempt_and_pending_artifact` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_understanding_store.py::test_revocation_and_cross_product_reads` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_understanding_store.py::test_corrections_survive_refresh` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_understanding_store.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S1 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
