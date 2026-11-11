## The problem in plain terms

There is no qualified full Product Context evaluation proving benefit over direct repository search. Legacy runners can self-assert identity, and existing live Knowledge selectors are blocked.

**The fix in one line:** Provide an independently checked, versioned harness and evidence-based engine choices that S12 can use for final acceptance.

## Description

- **Delivery owner:** S11 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Preparatory harness qualification, source-pinned task fixtures, current/direct baselines, bounded documentation/structural engine comparisons and versioned reports.
- **Out of scope:** Claiming new capabilities already pass, implementing their production behavior, mandatory selection of any upstream engine, or exact-match model prose grading.
- **Dependencies:** None; start from existing contracts. Contributes EC-04, EC-08.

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

A permissive evaluator could certify fabricated evidence or bypass real Product identity. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/tests/eval/run_eval.py`, `tests/e2e/tools/runner.py`, `modules/L5-services/tests/live/devops/context.py`.

1. Baseline preparation is merged (PRs #9812/#9815/#9817/#9819). [CI qualification](https://github.com/aws-e/adp/actions/runs/42852313290) passed two fresh 14/14 runs with actual OIDC and cleanup. Extend it; future capability cases remain unaccepted.

2. Use pinned ADP and unrelated Python/TS-JS sources, two repositories plus a document, two Products/tenants and a prior admitted L5 result. Compare direct tools, current Context and enhanced Context on the same tasks/revisions. Measure correctness, citation validity, missed/false edges, task outcome, elapsed time and metered usage; publish deltas without invented improvement thresholds.

3. Evaluate OpenWiki versus DeepWiki and existing parsers versus selected Graphify/Understand Anything components under recorded model/configuration and cost bounds. Test body-only refresh, incremental resume, isolation and licensing/packaging fit. Publish qualified defaults and unavailable/rejected alternatives; do not install all engines.

4. Proposed runner command: python3 modules/agent-context/eval/product_context/runner.py --mode MODE --wave WAVE --target-config PRIVATE_CONFIG --output REPORT. Modes are qualify, integration and live; wave is w1/w2/w3. Reports carry requirements/code/harness/fixture revisions, per-case attempts, verdicts, usage and cleanup. Exit 0 requires every selected required assertion; skips/missing assertions cannot satisfy acceptance.

5. Own automatic merge-to-wave CI, isolated integration/cleanup fixtures and [native evidence binding](https://github.com/aws-e/adp/blob/main/docs/delivery-flow/plans/adp-8149/evaluation-binding.md), including exact-source dispatch and retry controls. Candidate comparisons and all wave selectors remain W1 work.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Harness<br>`modules/agent-context/eval/product_context/` | `engines.py` | `runner.py`<br>`report.schema.json`<br>`cases.json`<br>`targets.py` |
| Evaluation CI | `.github/workflows/product-context-evaluation-dispatch.yml` | `.github/workflows/product-context-evaluation.yml`<br>`modules/agent-context/scripts/product-context-ci.py`<br>`tests/e2e/tools/runner.py` |
| Controls and methodology | `modules/agent-context/tests/eval/test_product_context_evaluator.py`<br>`docs/product-context/engine-decisions.md` | `docs/product-context/evaluation-method.md` |

## Deployment

Preparation precedes registration; live fixture access and external inference use existing scoped authority and approved bounds. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Run evaluator qualification twice with fresh owned fixture namespaces and genuine scoped clients; inject wrong Product, fabricated citation and stale-revision controls. | Supported positive controls pass; every faulty control is rejected; both runs retain fixture/identity provenance and successful owned cleanup. | Assertions | Pre-merge / S11; live / S12 |
| AC-02 | Given scoped fixture, when: Remove an expected assertion, skip a required selector, or fail cleanup in an otherwise passing report. | Validation/exit status is nonzero or incomplete; absent/blocked/skipped results are never counted as passed. | Assertions | Pre-merge / S11; live / S12 |
| AC-03 | Given scoped fixture, when: Run direct-search/current-Context baselines and bounded candidate comparisons on the identical pinned task set. | Report identifies all revisions/model differences, task outcomes and usage; selected engine decisions cite observations; rejected engines leave the ADP baseline available. | Assertions | Pre-merge / S11; live / S12 |
| AC-04 | Given scoped fixture, when: Inject an unavailable-capability fault and provide differently worded answers containing identical supported facts. | The fault remains failed/incomplete even after delivery; equivalent wording is scored by evidence/task assertions, not string equality or an uncalibrated judge. | Assertions | Pre-merge / S11; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/eval/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-e2e | `test_product_context_evaluator.py::test_qualified_transport_and_fault_controls` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_missing_assertion_and_cleanup_fail_closed` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_comparison_provenance_and_engine_decisions` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_missing_capability_and_semantic_oracles` | planned |

**Execution:** `python3 -m pytest modules/agent-context/tests/eval/test_product_context_evaluator.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S11 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
