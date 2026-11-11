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

## Impact analysis

Inferred or name-matched paths can misdirect incident analysis and code changes. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/door/structural_backend.py`, `modules/agent-context/images/ingestion/iac_terraform_parser.py`, `modules/gateway/src/agentauth/product_knowledge.py`.

1. Propose knowledge___trace and POST /agent-context/products/{product_id}/trace. Input is a qualified entity/endpoint target, optional source-binding filters and bounded depth/node limits. Start with default depth 3 (maximum 8), at most 200 returned entities; invalid limits return 422. Preserve edge direction/type, source spans, analyzed revision and extracted/inferred/observed origin.

2. Compose S2 admitted relationships into ordered paths. Reuse supported existing code/IaC extraction, and add only narrow missing adapters required by the declared fixture path. A name match is not a join; an unavailable intermediate transition terminates with an explicit gap rather than guessing.

3. Use the graph-disabled S2 reader, rechecking authorization for every returned entity/edge and source. No path may traverse hidden records and then reveal them in summaries. Deduplicate cycles and report truncation/coverage.

4. Own trace assembly and its API/tool/CLI descriptor wiring; S5 owns visual rendering. Reuse S3's common route/response plumbing once available, without moving extraction into a query handler. Preserve the separate OpenTelemetry door/tracing.py module.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Trace read model<br>`modules/agent-context/door/` | `trace_backend.py` | `server.py` |
| Clients and authority<br>`modules/gateway/` |  | `src/agentauth/product_knowledge.py`<br>`cli/adp-knowledge.py`<br>`src/internal/tools_knowledge.py`<br>`src/knowledge/understanding_routes.py` (after S3) |
| Validation<br>`modules/agent-context/tests/` | `integration/test_product_trace.py` | `unit/test_structural_security_boundary.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_trace.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S4 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
