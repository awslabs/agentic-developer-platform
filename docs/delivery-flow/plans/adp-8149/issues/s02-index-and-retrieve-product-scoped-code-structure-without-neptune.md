## The problem in plain terms

Product registrations have no independently scoped structural index, and their structural verbs are intentionally rejected. Reusing a repository-global fallback would cross Product boundaries.

**The fix in one line:** Publish qualified Python/TS-JS structure and serve target-based Product understand from admitted snapshots.

## Description

- **Delivery owner:** S2 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Selected structural adapter, files/symbols/imports/supported calls, Product-qualified readers, bounded graph-disabled traversal and tool authority wiring.
- **Out of scope:** New graph database, universal framework/runtime inference, personal/global index migration and natural-language explain.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789, https://github.com/aws-e/adp/issues/9793, https://github.com/aws-e/adp/issues/9790. Contributes EC-01, EC-02, EC-05, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027 |
| Feature IDs | MOD-027-F002, MOD-027-F003, MOD-027-F004 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — one existing-parser adapter and qualified graph-disabled reader, not a new parser or graph service.

## Impact analysis

Removing current guards before Product-safe storage exists can leak global structural data. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/images/ingestion/scip_indexer.py`, `modules/agent-context/images/ingestion/scip_ingester.py`, `modules/agent-context/door/structural_backend.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

Use existing isolated Python/TS-JS parser/SCIP output against S9 snapshots. Publish S1 files/symbols/imports/statically supported calls with qualified identities, spans and analyzed/producer revisions. Unknown dynamic calls stay unknown. Existing default can proceed without installing an optional candidate; S11 provides qualified comparisons, not a dependency on all engines.

Read exact admitted Product artifacts only after current registry/source checks; bounded traversal works without Neptune. Never write/read the repository-global code-index key for Product requests. Target-based understand takes Product plus binding/asset disambiguator; ambiguity/truncation/coverage is explicit. Relax Gateway/Door allowlists together only after safe storage and tests exist; preserve legacy personal behavior. S2 owns actual MCP structural transport checks and producer integration; other derived views stay in S4/S5/S7.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s2`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Index a pinned Python/TS-JS fixture with independently enumerated files, imports and calls; invoke Product understand with Neptune disabled. | Supported expected definitions/edges and source spans are returned at the analyzed revision; unsupported dynamic edges remain unknown rather than fabricated. | Assertions | Pre-merge / S2; live / S12 |
| AC-02 | Given scoped fixture, when: Register the repository at different revisions in two Products plus personal scope; query Product structure and verify unchanged personal behavior. | Each Product gets its active structure; personal structural behavior remains unchanged and cannot expose Product data. Equal names do not join scopes. | Assertions | Pre-merge / S2; live / S12 |
| AC-03 | Given scoped fixture, when: Remove a Context entry/artifact or revoke caller read access while a legacy global artifact remains present. | Product request is unavailable/denied as appropriate and never falls back to the legacy artifact or returns protected content. | Assertions | Pre-merge / S2; live / S12 |
| AC-04 | Given scoped fixture, when: Use ambiguous symbol targets and traversal limits, then exercise unchanged legacy target-based understand. | Ambiguity and truncation are explicit and bounded; Product caller selects a qualified source; supported legacy response behavior is retained. | Assertions | Pre-merge / S2; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_structure.py::test_known_structure_without_neptune` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_structure.py::test_independent_registrations` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_structure.py::test_no_legacy_fallback_on_missing_or_revoked_source` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_structure.py::test_disambiguation_bounds_and_compatibility` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_structure.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S2 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
