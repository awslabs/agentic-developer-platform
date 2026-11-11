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

## Impact analysis

False joins, premature publication or stale authority corrupt every dependent feature. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/gateway/src/knowledge/ingestion_authority.py`, `modules/agent-context/alembic/versions/015_product_knowledge.py`, `libs/python/adp-common/src/adp_platform_common/l5_contributions/contract.py`.

1. Add schema_version=1 understanding records separately from the existing business Context model and L5 v1 envelope. Scope comes from the authenticated source/attempt authority. Preserve native record_ref, originating Project, asset/binding generation, analyzed revision/hash, producer/version/configuration, artifact version and source spans.

2. Define proposed Context-owned snapshot/entity/relationship/item/publication/annotation tables. Qualify identity by tenant, Product and native source; equal display names never merge. Directed edge type and origin distinguish extracted/observed/inferred claims. Preserve original confidence labels, conflicts and correction history.

3. Publication identity is source snapshot + producer version + configuration revision. Validate referenced S3 object version/digest before atomically admitting metadata; pending uploads stay invisible. Replays return the original receipt; a late attempt cannot replace a newer active generation. Reuse attempt-confined S3 grants and selected Product encryption.

4. Apply Context-entry/read-authority and L5 invalidation distinctly from connection loss; retained imports follow existing Product membership. Add exact-version artifact/checkpoint admission through ingestion_storage.py, with only server-resolved compatible object versions. Optional absent evidence yields explicit coverage, while wrong-scope or revoked evidence is denied. S10 translates admitted L5 envelopes through this model without coercing extraction into an L5 result kind.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Contracts<br>`libs/python/adp-common/src/adp_platform_common/product_understanding/` | `__init__.py`<br>`contract.py`<br>`validation.py` |  |
| Context storage<br>`modules/agent-context/` | `agent_context/understanding/__init__.py`<br>`agent_context/understanding/store.py`<br>`alembic/versions/019_product_understanding.py` |  |
| Authority integration<br>`modules/gateway/src/` | `knowledge/correction_routes.py` | `knowledge/ingestion_authority.py`<br>`internal/ingestion_control_routes.py`<br>`knowledge/ingestion_storage.py`<br>`knowledge/routes.py` |
| Validation | `libs/python/adp-common/tests/test_product_understanding_contract.py`<br>`modules/agent-context/tests/integration/test_product_understanding_store.py` | `modules/agent-context/tests/test_migrations.py`<br>`modules/gateway/tests/internal/test_ingestion_control_postgres.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_understanding_store.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S1 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
