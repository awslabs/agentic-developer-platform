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

**Size: Medium** — five envelope variants through existing durable consumers and supported reads, not five new integrations.

## Impact analysis

Replicated service state or permissive reads can produce stale findings, duplicate spending or expanded authority. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/door/l5_contributions.py`, `libs/python/adp-common/src/adp_platform_common/l5_contributions/http.py`, `modules/gateway/src/products/l5_consumer_routes.py`, `modules/L5-services/src/l5_services/devops/context.py`.

Reuse the existing five-kind L5 envelope, durable Context receiver, current-authority and usage-receipt clients. Translate admitted summaries/native evidence into S1 projections; do not recreate l5_contribution_records, queues, provider SDKs or publication recovery. Record a capability matrix for summary/detail/export; unverified opaque memory is unavailable. Existing receiver responses are 200/202, not a new 201 protocol.

Use supported owning-service reads only under genuine caller/task authority; never peer databases or the human-only receipt route as an agent bypass. Matching qualified native revisions deduplicate; distinct revisions/confidence/conflicts remain attributable. Tombstones prevent replay resurrection in projections, cache/read release and task usage. Return normalized evidence, native links, revisions/times and coverage to S3.

Five-kind replay/invalidation is pre-merge contract coverage. A controlled later-consumer verifies adapter receipts locally; S16/S12 own actual later task consumption of one real prior result with zero new assessments in W3. Do not block this merge on that future runtime. Preserve #8693/#8879 producer ownership.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s10`; behavior, not paths, bounds implementation.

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

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_l5_context.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S10 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
