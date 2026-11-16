## The problem in plain terms

Humans have no Product-wide map that explains component responsibilities and lets them inspect the same qualified relationships agents consume.

**The fix in one line:** Provide an accessible Product Explore view and a matching structured component map.

## Description

- **Delivery owner:** S5 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Product/repository/component grouping, bounded map read model, summaries, evidence and optional trace drill-down.
- **Out of scope:** A separate graph store, mandatory Graphify viewer, complete runtime topology, and a second retrieval implementation in the frontend.
- **Dependencies:** https://github.com/aws-e/adp/issues/9794, https://github.com/aws-e/adp/issues/9796. Contributes EC-02, EC-04, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F001, MOD-027-F004 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — one grouping endpoint and accessible list-first Explore view; no viewer framework.

## Impact analysis

A visually convincing map can imply false relationships or leak a previous Product's state. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/frontend/src/pages/Knowledge.tsx`, `modules/gateway/frontend/src/components/knowledge/AssetTypeIcon.tsx`, `modules/gateway/frontend/src/components/ui/LineIcon.tsx`.

GET .../map and understand view=map return bounded qualified components/groups, supported edges, source/evidence revisions and coverage from S2/S3. Preserve target/definitions semantics; CLI uses the same contract. Server owns joins and summaries. No separate graph store or Graphify viewer is required.

Explore remains in existing Product Knowledge, initially list-first with shared Cards/Tabs/Badge/Alert/icons, keyboard selection and evidence drill-down. S4 trace expansion is optional. Reset selection and discard delayed responses on Product switch. Mixed/stale/partial/truncated data is visible, not an observed empty architecture. Test real component navigation/switch behavior separately from map API identity/hidden-source tests. Same-name sources stay separate; Neptune is not required.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s5`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Open a Product map in the UI and retrieve the matching structured view through Product understand and CLI. | Group/component/edge IDs and analyzed versions agree; selecting a component reveals its responsibility and authorized source evidence. | Assertions | Pre-merge / S5; live / S12 |
| AC-02 | Given scoped fixture, when: Use keyboard navigation/list alternative, follow a supported trace, and switch Products during a delayed request. | Navigation and evidence remain accessible; the old Product's delayed data does not enter the new view; unavailable traces are explicitly optional. | Assertions | Pre-merge / S5; live / S12 |
| AC-03 | Given scoped fixture, when: Return mixed-version, truncated or partially unavailable source data with Neptune disabled. | Coverage and limits are visible in both views; existing components remain inspectable and missing data is not represented as an observed empty architecture. | Assertions | Pre-merge / S5; live / S12 |
| AC-04 | Given scoped fixture, when: Map same-name components from different source identities and hide one source from the caller. | No false merge or hidden source details appear in nodes, summaries, edges or evidence links. | Assertions | Pre-merge / S5; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_map.py::test_ui_and_agent_share_map_identity` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_map.py::test_accessible_navigation_and_product_switch` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_map.py::test_graph_disabled_partial_and_truncated_map` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_map.py::test_qualified_joins_and_hidden_sources` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_map.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S5 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
