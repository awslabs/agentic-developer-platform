## The problem in plain terms

Users can inspect individual definitions but cannot follow a supported feature through its endpoint, handler, worker or data relationships with evidence.

**The fix in one line:** Return bounded, source-backed feature traces while distinguishing observed paths, inference and missing transitions.

## Description

- **Delivery owner:** S4 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Typed trace query/read model, supported relationship composition and API/MCP/CLI parity.
- **Out of scope:** Universal runtime discovery, duplicating parser extraction, reimplementing the legacy framework-route epic and asserting wiki links as calls.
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

**Size: Medium** — bounded traversal over admitted facts and thin client adapters, not runtime discovery.

## Impact analysis

Inferred or name-matched paths can misdirect incident analysis and code changes. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/door/structural_backend.py`, `modules/agent-context/images/ingestion/iac_terraform_parser.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

POST .../trace and knowledge___trace take qualified target/source filters and depth 3/maximum 8, maximum 200 entities (invalid bounds 422). Compose S2 typed directed relationships with evidence/origin/revision; use the graph-disabled reader. Missing transition ends with a gap; same names never imply a join. Deduplicate cycles, sort qualified IDs and expose truncation.

Recheck every source/edge and do not traverse hidden intermediates into revealing summaries. Use existing supported extraction; no new framework-route epic, topology collector or query-time parsing. Own API/MCP/CLI discovery/admission parity through existing S3 plumbing; S5 owns optional visualization. Keep door/tracing.py for OpenTelemetry unchanged. Actual transport and independently authored expected paths are required tests.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s4`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Trace an independently enumerated endpoint -> handler -> worker/data path with Neptune disabled. | The supported ordered path and typed evidence match the fixture; source spans/revisions are resolvable through authorized reads. | Assertions | Pre-merge / S4; live / S12 |
| AC-02 | Given scoped fixture, when: Introduce a similarly named handler in another repository and mark a runtime edge inferred. | No name-only join is made; inferred edges remain visibly inferred and are not promoted to observed calls. | Assertions | Pre-merge / S4; live / S12 |
| AC-03 | Given scoped fixture, when: Remove an intermediate edge or invalidate a Context entry/caller read grant used by the path. | The gap/partial status is explicit; hidden source content is absent, including from path summaries and source links. | Assertions | Pre-merge / S4; live / S12 |
| AC-04 | Given scoped fixture, when: Traverse a cycle and a graph exceeding the configured depth/node bounds through API/MCP/CLI. | All clients return bounded deterministic paths, truncation and coverage; no unbounded traversal or authorization expansion occurs. | Assertions | Pre-merge / S4; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_trace.py::test_known_feature_path` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_trace.py::test_ambiguous_and_inferred_edges` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_trace.py::test_missing_and_revoked_transition` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_trace.py::test_cycle_limits_and_client_parity` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_trace.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S4 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
