## The problem in plain terms

There is no qualified full Product Context evaluation proving benefit over direct repository search. Legacy runners can self-assert identity, and existing live Knowledge selectors are blocked.

**The fix in one line:** Provide an independently checked, versioned harness and evidence-based engine choices that S12 can use for final acceptance.

## Description

- **Delivery owner:** S11 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Remaining fixture/cleanup/CI plumbing, pinned direct/current baselines and bounded engine decisions; completed qualification is retained.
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

**Size: Medium** — extend a qualified runner, isolated fixture lifecycle and exact-source evidence producer; no production feature work.

## Impact analysis

A permissive evaluator could certify fabricated evidence or bypass real Product identity. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/tests/eval/run_eval.py`, `tests/e2e/tools/runner.py`, `modules/L5-services/tests/live/devops/context.py`.

The baseline runner and qualification are implemented; GitHub run 42852313290 succeeded at 42a61b40a9ad7337649c5bbc2717a4b9d5b3858a. Do not repeat preparation as a prerequisite. Integration/live runner modes currently lack a cleanup observer and cannot pass.

Own shared fixture setup/independent cleanup, fail-closed report validation and deduplicated wave/source CI evidence. Preserve failed attempts. Validate immutable reviewed-main source/ref before protected credentials; do not dispatch moving main as an exact source. W1/W2 use isolated services; W3 production is S12 after authorized rollout. Each feature owner implements its selectors in its own story; S11 must not wait for downstream features before merging.

Pin ADP and unrelated Python/TS-JS tasks plus document/L5 fixtures and independent fact/edge oracles. Record direct/current baseline correctness, citations, elapsed time and usage. Prefer existing isolated parsers and one documentation adapter. Record optional candidate version/license/availability and a bounded comparison only when useful; unavailable OpenWiki/Graphify/Understand Anything is not a prerequisite or a reason to install all engines. S12 owns final enhanced comparison. Missing assertions, cleanup failure and unavailable required features remain incomplete; wording differences are not failures when the same supported facts hold.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s11`; behavior, not paths, bounds implementation.

## Deployment

Preparation is already merged; remaining code does not require repeated qualification; live fixture access and external inference use existing scoped authority and approved bounds. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Run evaluator qualification twice with fresh owned fixture namespaces and genuine scoped clients; inject wrong Product, fabricated citation and stale-revision controls. | Supported positive controls pass; every faulty control is rejected; both runs retain fixture/identity provenance and successful owned cleanup. | Assertions | Pre-merge / S11; live / S12 |
| AC-02 | Given scoped fixture, when: Remove an expected assertion, skip a required selector, or fail cleanup in an otherwise passing report. | Validation/exit status is nonzero or incomplete; absent/blocked/skipped results are never counted as passed. | Assertions | Pre-merge / S11; live / S12 |
| AC-03 | Given scoped fixture, when: Run direct-search/current-Context baselines; record optional candidate availability and bounded comparison decisions on the identical pinned task set. | Report identifies all revisions/model differences, task outcomes and usage; selected engine decisions cite observations; rejected engines leave the ADP baseline available. | Assertions | Pre-merge / S11; live / S12 |
| AC-04 | Given scoped fixture, when: Inject an unavailable-capability fault and provide differently worded answers containing identical supported facts. | The fault remains failed/incomplete even after delivery; equivalent wording is scored by evidence/task assertions, not string equality or an uncalibrated judge. | Assertions | Pre-merge / S11; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/eval/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-e2e | `test_product_context_evaluator.py::test_qualified_transport_and_fault_controls` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_missing_assertion_and_cleanup_fail_closed` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_comparison_provenance_and_engine_decisions` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_evaluator.py::test_missing_capability_and_semantic_oracles` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/eval/test_product_context_evaluator.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S11 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
