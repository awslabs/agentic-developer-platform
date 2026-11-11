> Part of https://github.com/aws-e/adp/issues/8149. Run-only evaluation after [S12](https://github.com/aws-e/adp/issues/9801) are deployed at the qualified release.

## Description

Independently evaluate W3 using S11's qualified harness and the exact merged/released source revision. This is installed live acceptance. Use one evaluation for this wave. The evaluator runs existing checks; missing/incorrect harness implementation is owned by S11 or the responsible story.

## Checks (all required cases must execute and pass)

1. Run the proposed qualified entry point:

   `python3 modules/agent-context/eval/product_context/runner.py --mode live --wave w3 --target-config "$ADP_CONTEXT_TARGET_CONFIG" --output "$ADP_CONTEXT_REPORT_DIR/w3.json"`

   Expected: exit 0 only when every case in the versioned required-case manifest executed and passed, with successful owned cleanup. Harness/fixture/requirements/source/target revisions must match the invocation. Baseline runner exists; future wave selectors and integration remain S11 deliverables.

2. Inspect the structured report using the declared report contract:

   `jq -e '.wave == "w3" and .mode == "live" and .counts.required > 0 and .counts.passed == .counts.required and .counts.failed == 0 and .counts.blocked == 0 and .counts.skipped == 0 and .counts.not_run == 0 and .cleanup.status == "passed"' "$ADP_CONTEXT_REPORT_DIR/w3.json"`

   Expected: exit 0. The runner independently verifies all manifest case IDs and assertions; these counters alone cannot replace that verification.

3. Required behavior coverage:
   - S12 AC-01/02: preparation receipt, effective promotion control, complete dependency build coverage, exact installed artifacts/schema and at most two backend/worker rollouts.
   - S12 AC-03: real UI/Chat/CLI/MCP journeys across two repositories/document/L5 evidence; no synthetic identity headers or helper-only substitute.
   - S12 AC-04: interrupted work/promotion recovery, compatible rollback, retained corrections/evidence and owned cleanup.
   - EC-01–08: final graph-disabled/partial-provider/denial cases and direct/current/enhanced comparison; reported outcomes and usage, without an invented improvement threshold.
   - Independently compare before/after L5 assessment counters: delta must be zero.

4. For every frontend/backend interaction, compare actual response fields with the shared contract and frontend consumers using the runner's versioned assertions. Expected: required consumer fields exist; fixtures use supported fields; private/revoked data is absent. Call the actual installed endpoints with genuine current authority.

Source: the named story AC/scenario tables and [versioned test strategy](https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md). Future selectors are implemented and qualified before this evaluation is eligible; no skipped case satisfies acceptance.

## Defect protocol

Record the exact failing case/command, expected predicate, observed result and tested revision without credentials/private target details. The owning story's delivery owner repairs in-scope work; substantial new work becomes a linked defect under #8149 using the repository defect template. Reuse an existing matching defect. This run-only issue performs no implementation and filing does not dispatch anything. Re-run after the corrected compatible build; retain all attempts. Close only after one complete passing run and required cleanup.

## Evaluation report

State readiness for this wave's declared boundary; include required/passed/failed/blocked/skipped/not-run counts, source/requirements/harness/fixture/target revisions, evidence references, usage and cleanup. Distinguish integration from live observations. Keep private configuration and evidence in protected storage; publish a redacted summary and authorized evidence references. Machine acceptance uses the verified harness binding under the owner's accepted policy.

Story criteria: [S12](https://github.com/aws-e/adp/issues/9801).

Binding: [native machine evidence contract](https://github.com/aws-e/adp/blob/main/docs/delivery-flow/plans/adp-8149/evaluation-binding.md). CI produces exact-source reports automatically; baseline `qualify` cannot satisfy this wave.
