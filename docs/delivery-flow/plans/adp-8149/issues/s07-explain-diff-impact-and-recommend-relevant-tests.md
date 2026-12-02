## The problem in plain terms

The existing impact verb accepts a symbol/file target. Agents reviewing a change need its affected dependencies and relevant tests, including behavior-only edits and incomplete coverage.

**The fix in one line:** Extend impact with a bounded qualified diff and evidence-backed, advisory validation recommendations.

## Description

- **Delivery owner:** S7 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Diff/base/head parsing, changed-entity resolution, supported cross-repository impact and test relevance.
- **Out of scope:** Automatic edits/test execution, universal test completeness, dead-code analysis and new graph infrastructure.
- **Dependencies:** https://github.com/aws-e/adp/issues/9794, https://github.com/aws-e/adp/issues/9796. Contributes EC-02, EC-04, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027 |
| Feature IDs | MOD-027-F001, MOD-027-F004 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — pinned diff mapping and a read-only impact panel, using existing traversal.

## Impact analysis

Incomplete impact presented as certainty can omit necessary tests or point agents at unrelated files. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/door/structural_backend.py`, `modules/agent-context/tests/unit/test_cross_repo_impact.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

Extend impact with either existing target or qualified diff (source_binding_id, base_revision, head_revision, UTF-8 diff up to 32 KiB), never both. Preserve the complete MCP envelope under 65,536 bytes and traversal limits; invalid input 422, current authority still required. Resolve body edits/deletions/supported renames only against exact S2 revisions; missing indexed revision is explicit, never latest fallback.

Return affected entities/components and advisory candidate tests, each with edge/span/reason and revisions. Direct dependencies and filename heuristics have distinct labels; incomplete coverage is not proof of no impact. Reuse S3 routes and graph-disabled traversal; optional traces do not block. Add a small read-only Impact panel and thin API/MCP/CLI parity. No command, edit or test executes. Own actual UI/payload/legacy regressions and false-name/cross-source denial checks.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s7`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Submit a known diff, including a function-body-only edit, with pinned base/head revisions. | Expected dependents and explicitly related tests are returned with supporting edges/spans; the behavior-only edit is analyzed. | Assertions | Pre-merge / S7; live / S12 |
| AC-02 | Given scoped fixture, when: Submit deleted/renamed/ambiguous symbols or a change in an unindexed region. | Changes without a supported mapping and coverage gaps are explicit; missing coverage cannot prove no impact. | Assertions | Pre-merge / S7; live / S12 |
| AC-03 | Given scoped fixture, when: Traverse into an unauthorized source and include a same-name symbol in an unrelated repository. | Hidden source details and false joins are absent; authorized affected components remain attributable. | Assertions | Pre-merge / S7; live / S12 |
| AC-04 | Given scoped fixture, when: Exercise maximum/oversized MCP payloads and traversal limits, legacy impact, the human Impact panel and recommendation side effects. | MCP rejects oversized envelopes, UI/API results agree, legacy behavior is compatible, and no suggested command/edit executes. | Assertions | Pre-merge / S7; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_diff_impact.py::test_known_diff_dependents_and_tests` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_diff_impact.py::test_unresolved_changes_and_incomplete_coverage` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_diff_impact.py::test_scope_and_false_cross_repo_edges` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_diff_impact.py::test_bounds_legacy_and_advisory_only` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_diff_impact.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S7 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
