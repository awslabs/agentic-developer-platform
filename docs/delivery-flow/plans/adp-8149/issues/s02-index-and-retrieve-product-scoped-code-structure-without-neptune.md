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

## Impact analysis

Removing current guards before Product-safe storage exists can leak global structural data. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/images/ingestion/scip_indexer.py`, `modules/agent-context/images/ingestion/scip_ingester.py`, `modules/agent-context/door/structural_backend.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

1. Consume S11's qualified structural decision through an adapter contract; reuse isolated parser/SCIP components where suitable. Run against S9's pinned snapshot and convert parser output to S1 entities/relationships. Initial supported languages are Python and TS/JS; unknown/dynamic relationships carry explicit coverage limits.

2. Publish immutable graph/index artifacts using asset/attempt-confined Product grants and S1 admission. Preserve native symbol/file identities, spans, analyzed revision and producer version. Never write the legacy repository-global code-index key or substitute name-based ACL identity.

3. Add a Product-safe structural reader that resolves current registry/read/attempt authority before loading an exact admitted object version. Support bounded traversal without Neptune. Optional accelerated queries must have equivalent identity/filter semantics; no fallback from a failed Product lookup to legacy shared storage.

4. Extend target-based understand with Product scope and a source-binding/asset disambiguator. Return definitions/relationships, citations, analyzed versions and coverage without changing legacy target semantics. Update Product operation admission in Gateway and Door together only after this safe path exists; retain denial of unsupported paths.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Structural producer<br>`modules/agent-context/images/ingestion/` | `structural_adapters.py` | `scip_ingester.py`<br>`capability_plan.py` (after S9) |
| Product structural reads<br>`modules/` | `agent-context/door/product_structural.py` | `agent-context/door/server.py`<br>`gateway/src/agentauth/product_knowledge.py` |
| Validation<br>`modules/` | `agent-context/tests/integration/test_product_structure.py` | `agent-context/tests/unit/test_structural_security_boundary.py`<br>`agent-context/tests/unit/test_product_knowledge_retrieval.py`<br>`gateway/tests/agentauth/test_product_knowledge.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_structure.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S2 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
