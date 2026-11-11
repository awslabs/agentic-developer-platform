> Part of https://github.com/aws-e/adp/issues/8149. Run-only evaluation after [S4](https://github.com/aws-e/adp/issues/9797), [S5](https://github.com/aws-e/adp/issues/9798), [S7](https://github.com/aws-e/adp/issues/9799), [S8](https://github.com/aws-e/adp/issues/9800) are merged and available in the isolated integration target.

## Description

Independently evaluate W2 using S11's qualified harness and the exact merged/released source revision. This establishes code/integration acceptance; it does not claim a backend deployment. Use one evaluation for this wave. The evaluator runs existing checks; missing/incorrect harness implementation is owned by S11 or the responsible story.

## Checks (all required cases must execute and pass)

1. Run the proposed qualified entry point:

   `python3 modules/agent-context/eval/product_context/runner.py --mode integration --wave w2 --target-config "$ADP_CONTEXT_TARGET_CONFIG" --output "$ADP_CONTEXT_REPORT_DIR/w2.json"`

   Expected: exit 0 only when every case in the versioned required-case manifest executed and passed, with successful owned cleanup. Harness/fixture/requirements/source/target revisions must match the invocation. Baseline runner exists; future wave selectors and integration remain S11 deliverables.

2. Inspect the structured report using the declared report contract:

   `jq -e '.wave == "w2" and .mode == "integration" and .counts.required > 0 and .counts.passed == .counts.required and .counts.failed == 0 and .counts.blocked == 0 and .counts.skipped == 0 and .counts.not_run == 0 and .cleanup.status == "passed"' "$ADP_CONTEXT_REPORT_DIR/w2.json"`

   Expected: exit 0. The runner independently verifies all manifest case IDs and assertions; these counters alone cannot replace that verification.

3. Required behavior coverage:
   - S4 AC-01–04: known feature path, ambiguous/inferred edges, missing transitions and traversal limits.
   - S5 AC-01–04: matching UI/agent map identities, keyboard/list access, Product switching and partial coverage.
   - S7 AC-01–04: body-only diff impact, independently expected tests, incomplete-coverage semantics and no recommendation execution.
   - S8 AC-01–04: consumed bounded package, frozen grants, revocation recheck and optional-enrichment continuity.
   - Re-run W1's selected authorization, refresh and combined-retrieval regression cases at the same compatible revision.

4. For every frontend/backend interaction, compare actual response fields with the shared contract and frontend consumers using the runner's versioned assertions. Expected: required consumer fields exist; fixtures use supported fields; private/revoked data is absent. Use isolated real API/UI services; label stubs and defer provider/live claims to W3.

Source: the named story AC/scenario tables and [versioned test strategy](https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md). Future selectors are implemented and qualified before this evaluation is eligible; no skipped case satisfies acceptance.

## Defect protocol

Record the exact failing case/command, expected predicate, observed result and tested revision without credentials/private target details. The owning story's delivery owner repairs in-scope work; substantial new work becomes a linked defect under #8149 using the repository defect template. Reuse an existing matching defect. This run-only issue performs no implementation and filing does not dispatch anything. Re-run after the corrected compatible build; retain all attempts. Close only after one complete passing run and required cleanup.

## Evaluation report

State readiness for this wave's declared boundary; include required/passed/failed/blocked/skipped/not-run counts, source/requirements/harness/fixture/target revisions, evidence references, usage and cleanup. Distinguish integration from live observations. Keep private configuration and evidence in protected storage; publish a redacted summary and authorized evidence references. Machine acceptance uses the verified harness binding under the owner's accepted policy.

Story criteria: [S4](https://github.com/aws-e/adp/issues/9797), [S5](https://github.com/aws-e/adp/issues/9798), [S7](https://github.com/aws-e/adp/issues/9799), [S8](https://github.com/aws-e/adp/issues/9800).

Binding: [native machine evidence contract](https://github.com/aws-e/adp/blob/main/docs/delivery-flow/plans/adp-8149/evaluation-binding.md). CI produces exact-source reports automatically; baseline `qualify` cannot satisfy this wave.
