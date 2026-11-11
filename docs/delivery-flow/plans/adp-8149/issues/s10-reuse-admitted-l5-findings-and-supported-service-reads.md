## The problem in plain terms

L5 services already publish scoped results, but those receipts do not yet provide a combined Product understanding query or prove later agent use.

**The fix in one line:** Make admitted service knowledge searchable and reusable while preserving native ownership and current authority.

## Description

- **Delivery owner:** S10 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** All five L5 publication kinds, normalized projections, supported read/export matrix, bounded service-read adapters and later task-use evidence.
- **Out of scope:** New scans/assessments, duplicate service databases/collectors, fabricated provider memory exports and replacement of existing publication recovery.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789. Contributes EC-02, EC-05, EC-06, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027 |
| Feature IDs | MOD-027-F001, MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

## Impact analysis

Replicated service state or permissive reads can produce stale findings, duplicate spending or expanded authority. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/door/l5_contributions.py`, `libs/python/adp-common/src/adp_platform_common/l5_contributions/http.py`, `modules/gateway/src/products/l5_consumer_routes.py`, `modules/L5-services/src/l5_services/devops/context.py`.

1. Consume existing admitted Security, DevOps, FinOps, Transform and Well-Architected projections; preserve native contribution/result revision, destination, scope and causal identity. Extend Context projection indexing through S1, not service execution or business Contribution schemas. Native receiver statuses are 200/202; reconcile older 201 documentation rather than changing clients blindly.

2. Maintain a per-service capability matrix for published summary, detailed read, artifact export and unavailable opaque context. Additional reads use the owning service's supported API and genuine caller/service authority; Context never reads a peer database. The existing human-only Product receipt route is not an agent authorization bypass.

3. Deduplicate a projection and a service read only when their qualified native revision matches. Preserve contradictions, native confidence and unavailable DevOps topology/memory. Replayed publication, tombstones and current-grant checks must reach indexes, cache entries, artifacts and composed answers.

4. Expose S3 with one normalized read adapter interface: source identities, evidence items, coverage/status, observed/analyzed times and native detail links. Record a later authorized task's usage receipt and independently demonstrate its cited decision consumed the prior result. A receipt alone is not proof of benefit.

5. Keep #8693/#8879 producer ownership and native hierarchy; reuse their durable recovery and invalidation implementation. All five kinds need contract replay coverage; at least one existing real result must pass result -> Context -> later task readback with zero new assessment submissions.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Context service adapters<br>`modules/agent-context/` | `agent_context/understanding/l5_adapters.py`<br>`door/service_context.py` | `door/l5_contributions.py` |
| Authority mediation<br>`modules/gateway/src/` |  | `internal/l5_consumer_routes.py`<br>`l5_consumer_authority.py` |
| Capability documentation<br>`docs/product-context/` | `l5-capabilities.md` |  |
| Validation | `modules/agent-context/tests/integration/test_product_l5_context.py` | `libs/python/adp-common/tests/test_l5_durable_consumers.py`<br>`modules/gateway/tests/products/test_l5_consumer_task_authority.py` |

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Replay fixtures for all five result kinds, including lost acknowledgement and duplicate source revision. | One admitted native identity and projection survive; normalization preserves evidence and source meaning; no provider execution is invoked. | Assertions | Pre-merge / S10; live / S12 |
| AC-02 | Given scoped fixture, when: Read the same result through publication and a supported owning-service API, then request unavailable DevOps topology. | Matching revisions deduplicate; distinct revisions remain attributable; unsupported exports are explicitly unavailable without fabricated content or scraped provider memory. | Assertions | Pre-merge / S10; live / S12 |
| AC-03 | Given scoped fixture, when: Invalidate a result before/after indexing and repeat reads using cached projection and another Product/task. | Tombstones prevent resurrection and all read surfaces recheck authority; unauthorized content is not exposed. | Assertions | Pre-merge / S10; live / S12 |
| AC-04 | Given scoped fixture, when: Use a controlled later-consumer adapter for merge checks; after S3 prove combined readback, and in W3 compare a real prior result with actual S8 task consumption. | Merge checks prove scoped adapter/receipt behavior independently; W3 proves matching task decision/evidence and zero new assessments. | Assertions | Pre-merge / S10; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_l5_context.py::test_five_kind_replay_and_lineage` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_l5_context.py::test_read_deduplication_and_unavailable_exports` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_l5_context.py::test_invalidation_and_task_scope` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_l5_context.py::test_existing_result_to_later_task` | planned |

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_l5_context.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S10 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
