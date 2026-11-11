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

## Impact analysis

Incomplete impact presented as certainty can omit necessary tests or point agents at unrelated files. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/door/structural_backend.py`, `modules/agent-context/tests/unit/test_cross_repo_impact.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

1. Extend knowledge___impact and propose POST /agent-context/products/{product_id}/impact. Accept either the existing target form or a diff form with source_binding_id, base_revision, head_revision and diff text (maximum 32 KiB; complete MCP envelope below 65,536 bytes), plus bounded traversal settings. Reject ambiguous mixed forms and unqualified/out-of-scope sources with 422/authorization denial.

2. Map changed spans, including body-only edits, deletions and supported renames, to S2 entities at the specified revisions. Traverse admitted dependency edges and optionally S4 trace evidence; unrelated same-name symbols are excluded. Never fetch an unqualified latest graph as a substitute for the specified revision.

3. Return affected components/features and candidate tests with the evidence/reason for each recommendation, source revisions, unresolved changes and coverage. Direct test dependencies and heuristic filename conventions have distinct labels. Missing edges or unsupported language cannot yield an authoritative no-impact verdict.

4. Preserve legacy target-based impact response behavior. Add ProductImpactPanel in Context to inspect affected components and test reasons; MCP/CLI return the same qualified data. Recommendations remain advisory and confer no permission to run commands or edit files.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Diff analysis<br>`modules/agent-context/door/` | `diff_impact.py` | `server.py` |
| API and CLI<br>`modules/gateway/` | `frontend/src/components/knowledge/ProductImpactPanel.tsx` | `src/agentauth/product_knowledge.py`<br>`cli/adp-knowledge.py`<br>`frontend/src/pages/Knowledge.tsx`<br>`src/knowledge/understanding_routes.py` (after S3) |
| Validation<br>`modules/agent-context/tests/` | `integration/test_product_diff_impact.py` | `unit/test_cross_repo_impact.py`<br>`unit/test_structural_backend.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_diff_impact.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S7 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
