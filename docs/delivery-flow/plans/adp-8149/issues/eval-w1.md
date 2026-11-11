## The problem in plain terms

Merged code alone does not show that the wave's Product understanding works through its real interfaces.

**The fix in one line:** Independently evaluate W1 at its exact complete source and declared environment boundary.

## Description

- **Delivery owner:** independent wave evaluator; feature owner repairs; S12 integrates.
- **Size: Small** — run the existing qualified harness and assess its report; implement no tests or product behavior here.
- **Completion boundary:** One complete passing integration report, independently verified assertions/provenance and owned cleanup. Integration does not claim deployed acceptance.
- **Depends on:** [S1](https://github.com/aws-e/adp/issues/9789), [S11](https://github.com/aws-e/adp/issues/9790), [S14](https://github.com/aws-e/adp/issues/9791), [S9](https://github.com/aws-e/adp/issues/9793), [S2](https://github.com/aws-e/adp/issues/9794), [S6](https://github.com/aws-e/adp/issues/9795), [S10](https://github.com/aws-e/adp/issues/9792), [S3](https://github.com/aws-e/adp/issues/9796), [S15](https://github.com/aws-e/adp/issues/9831); terminal source is S15's accepted merge. W3 also requires the existing authorized deployment checkpoint and exact installed release.
- **Lineage:** native child of https://github.com/aws-e/adp/issues/8149; MOD-027/MOD-017, existing Product understanding feature families. Retain native links and epic EC-01–08 mappings.

## Impact analysis

False-green or wrong-source evidence can accept missing/unauthorized behavior. Existing total/run/concurrency/expiry limits apply. No gate approval, workflow authority or deployment authority is granted by this issue.

## Design

### Reviewed / Approved Design

Use the existing runner/report validator and proposed revised case manifest. Keep original scenario IDs; include the S15 client and S16 consumption subclaims at their wave. Cumulative W1 coverage derives to 35 cases, not a case-count target. Required IDs/predicates must agree; counters alone never establish coverage.

S11 owns shared fixture/cleanup/evidence plumbing; every feature implements its own selectors; S12 owns final installed selectors and enhanced comparison. The baseline qualify report cannot satisfy this evaluation. Missing selectors/observers are implementation defects, not skipped passes. Keep graph-disabled, isolation/revocation, partial provider, replay/refresh, actual client and zero-new-assessment cases at their assigned phase.

The registered flow still binds the prior graph/manifests. Coordinator must reconcile the exact inert revision before owner acceptance, without resuming it. [Design, test controls and acceptance moves][r].

## Deployment

No deployment in W1/W2: isolated real API/Door/PostgreSQL/browser/CLI fixtures, labelled provider stubs. W3 uses genuinely installed services and existing target/deletion authority. S11 automatically produces exact-source W1/W2 CI evidence; S12 invokes the same producer after grouped rollout. No recurring human dispatch checkpoint. Cleanup deletes only owned fixtures and must be independently observed.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Invoke the runner below at S15's accepted source with the versioned required case set. | Every required ID/assertion passes, matching source/requirements/fixtures; no failed/blocked/skipped/not-run case. | Structured report and independent source/CI readback | Post-merge integration; wave evaluator |
| AC-02 | Verify fixture identity, current scope and cleanup; compare report to case manifest, not just counts. | Actual owned cleanup succeeds; wrong Product/citation/revision/missing assertion is rejected. W3 additionally verifies installed digests and assessment delta zero. | Case/attempt assertions and cleanup observer | Same run; wave evaluator |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | All IDs in the proposed W1 manifest; independent fixture oracles, fixed revisions/clock/config and bounded polling | automatic-integration | `cases.refinement.proposed.json`; feature selectors planned | planned |
| SCN-02 | AC-02 | Wrong-scope/evidence controls and independent cleanup; private target only for W3 | automatic-integration | existing runner validation; wave cleanup observer still to deliver | planned |

**Execution:** From repository root, with private configuration and output paths set by the authorized evaluator:

```bash
python3 modules/agent-context/eval/product_context/runner.py --mode integration --wave w1 --target-config "$ADP_CONTEXT_TARGET_CONFIG" --output "$ADP_CONTEXT_REPORT_DIR/w1.json"
```

The command exists; revised selectors/cleanup do not yet. Exit 0 is required only after all assertions and cleanup pass. Current missing integration/live cleanup must remain nonzero/incomplete. Record source/harness/requirements/fixture/target versions, attempts, usage and cleanup. Keep operational evidence private. On failure, owning story repairs the exact predicate, then rerun at the corrected compatible revision, retaining failed attempts; reuse matching defects and never dispatch from issue comments.

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
