> Part of https://github.com/aws-e/adp/issues/8149. Run-only evaluation after [S1](https://github.com/aws-e/adp/issues/9789), [S11](https://github.com/aws-e/adp/issues/9790), [S14](https://github.com/aws-e/adp/issues/9791), [S9](https://github.com/aws-e/adp/issues/9793), [S2](https://github.com/aws-e/adp/issues/9794), [S6](https://github.com/aws-e/adp/issues/9795), [S10](https://github.com/aws-e/adp/issues/9792), [S3](https://github.com/aws-e/adp/issues/9796) are merged and available in the isolated integration target.

## Description

Independently evaluate W1 using S11's qualified harness and the exact merged/released source revision. This establishes code/integration acceptance; it does not claim a backend deployment. Use one evaluation for this wave. The evaluator runs existing checks; missing/incorrect harness implementation is owned by S11 or the responsible story.

## Checks (all required cases must execute and pass)

1. Run the proposed qualified entry point:

   `python3 modules/agent-context/eval/product_context/runner.py --mode integration --wave w1 --target-config "$ADP_CONTEXT_TARGET_CONFIG" --output "$ADP_CONTEXT_REPORT_DIR/w1.json"`

   Expected: exit 0 only when every case in the versioned required-case manifest executed and passed, with successful owned cleanup. Harness/fixture/requirements/source/target revisions must match the invocation. Baseline runner exists; future wave selectors and integration remain S11 deliverables.

2. Inspect the structured report using the declared report contract:

   `jq -e '.wave == "w1" and .mode == "integration" and .counts.required > 0 and .counts.passed == .counts.required and .counts.failed == 0 and .counts.blocked == 0 and .counts.skipped == 0 and .counts.not_run == 0 and .cleanup.status == "passed"' "$ADP_CONTEXT_REPORT_DIR/w1.json"`

   Expected: exit 0. The runner independently verifies all manifest case IDs and assertions; these counters alone cannot replace that verification.

3. Required behavior coverage:
   - S1 AC-01–04: qualified identities/evidence, replay, current authority and preserved corrections.
   - S14 AC-01–04 / S9 AC-01–04: UI/API/CLI configuration parity, selected stages, actual worker recovery, body-only refresh and read-invalidating events versus connection loss/retained imports.
   - S2/S6 AC-01–04: graph-disabled supported structure and scoped generated guides/checkpoints.
   - S10 AC-01–04 / S3 AC-01–04: five-kind adapter/authority checks and combined answers after S3; actual S8 task-startup reuse is required in W3. Include cited answers, denied/cached reads and compatibility.
   - S11 AC-01–04: qualified evaluator/failure controls, pinned baselines/engine decisions and no fabricated future-feature passes.

4. For every frontend/backend interaction, compare actual response fields with the shared contract and frontend consumers using the runner's versioned assertions. Expected: required consumer fields exist; fixtures use supported fields; private/revoked data is absent. Use isolated real API/UI services; label stubs and defer provider/live claims to W3.

Source: the named story AC/scenario tables and [versioned test strategy](https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md). Future selectors are implemented and qualified before this evaluation is eligible; no skipped case satisfies acceptance.

## Defect protocol

Record the exact failing case/command, expected predicate, observed result and tested revision without credentials/private target details. The owning story's delivery owner repairs in-scope work; substantial new work becomes a linked defect under #8149 using the repository defect template. Reuse an existing matching defect. This run-only issue performs no implementation and filing does not dispatch anything. Re-run after the corrected compatible build; retain all attempts. Close only after one complete passing run and required cleanup.

## Evaluation report

State readiness for this wave's declared boundary; include required/passed/failed/blocked/skipped/not-run counts, source/requirements/harness/fixture/target revisions, evidence references, usage and cleanup. Distinguish integration from live observations. Keep private configuration and evidence in protected storage; publish a redacted summary and authorized evidence references. Machine acceptance uses the verified harness binding under the owner's accepted policy.

Story criteria: [S1](https://github.com/aws-e/adp/issues/9789), [S11](https://github.com/aws-e/adp/issues/9790), [S14](https://github.com/aws-e/adp/issues/9791), [S9](https://github.com/aws-e/adp/issues/9793), [S2](https://github.com/aws-e/adp/issues/9794), [S6](https://github.com/aws-e/adp/issues/9795), [S10](https://github.com/aws-e/adp/issues/9792), [S3](https://github.com/aws-e/adp/issues/9796).

Binding: [native machine evidence contract](https://github.com/aws-e/adp/blob/main/docs/delivery-flow/plans/adp-8149/evaluation-binding.md). CI produces exact-source reports automatically; baseline `qualify` cannot satisfy this wave.
