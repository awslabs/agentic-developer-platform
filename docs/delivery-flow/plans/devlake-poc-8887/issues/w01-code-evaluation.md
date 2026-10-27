> Part of [epic #8887](https://github.com/aws-e/adp/issues/8887). Wave 1 run-only evaluation. Run after all 12 implementation stories have verified merges; no deployment is required. Do not implement anything here.

## Description

Evaluate the code phase of the [POC flow](../README.md). Follow its [verification contract](../verification.md). These commands are planned S07 deliverables, not installed tools today. A missing runner, field inventory or required input blocks evaluation; it is not permission to implement it here. Named operators/acceptance owners and private manifests are resolved by S01. No work is dispatched by creating this issue.

## Checks (all must pass — no judgment calls)

1. `python3 modules/insights/poc/devlake/verify_campaign.py --phase code --manifest "$DEVLAKE_POC_MANIFEST" --plan docs/delivery-flow/plans/devlake-poc-8887/acceptance-mapping.json` exits 0, reports `PASS code`, and has zero missing, failed, skipped or not-run required code checks.
   Source: S01, S09, S12, S02, S10, S11, S03, S04, S05, S13, S06 and S07's implementation/Validation contracts; flow BUILD-SNN checks.
2. The same reader reports 12 exact source PR/review/verified-merge receipts, all required CI successful, and no unresolved source dependency. Each receipt resolves to provider evidence; a hand-written summary is insufficient.
3. The same reader proves scenario collection, independent-reader negative tests, pinned source/schema manifests, separate default-off roots, and qualified artifact/runtime finalizer entrypoints. S07's runner/reader and all named scenarios exist. No live acceptance is credited from this check.
4. The same reader reports release readiness: resolved private target/connection/account approval, accessible source fixtures, bounded costs, S11 exact live response-field inventory, operations executor and v2 delivery contracts, current shared capability handoffs and original #7295/V13 decisions. Missing readiness keeps release blocked without undoing valid code merges.

## Defect protocol

If any check fails:
1. File a NEW five-section defect issue using the repository defect template, quoting the exact failing command, redacted actual output and owning story.
2. Attach it as a native sub-issue of #8887.
3. Under accepted execution authority, dispatch the developer persona on the DEFECT using `adp-trigger`; never dispatch implementation on this evaluation or the merged story.
4. Re-run this evaluation after the defect PR passes checks and its merge is verified. Redeploy only changed installed artifacts; reuse the coherent release for verification-only repairs.
5. Close this issue ONLY when every required check passes in one complete evaluation run. No skipped/not-run required check counts as passed.
6. Post the passing transcript before closing; keep private evidence in its protected store and link a sanitized report.

## Evaluation report

Lead with whether this phase is ready. Include passed, failed, skipped and not-run counts and missing required checks. For each failure name the affected user workflow, next owner/action and defect link. Include exact commands and sanitized transcript under technical details; preserve release/evidence provenance privately. Human acceptance records the result; it does not manufacture runtime evidence or deployment authority.
