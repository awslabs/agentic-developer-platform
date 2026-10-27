> Part of [epic #8887](https://github.com/aws-e/adp/issues/8887). Wave 3 run-only evaluation. Run after S08 decision review and normal finalization have completed; no new application deployment is required. Do not implement anything here.

## Description

Evaluate the closure phase of the [POC flow](../README.md). Follow its [verification contract](../verification.md). These commands are planned S07 deliverables, not installed tools today. A missing runner, field inventory or required input blocks evaluation; it is not permission to implement it here. Named operators/acceptance owners and private manifests are resolved by S01. No work is dispatched by creating this issue.

## Checks (all must pass — no judgment calls)

1. `python3 modules/insights/poc/devlake/verify_campaign.py --phase closure --manifest "$DEVLAKE_POC_MANIFEST" --plan docs/delivery-flow/plans/devlake-poc-8887/acceptance-mapping.json` exits 0, reports `PASS closure`, and reports all 44 ACs and ten ECs accounted for with all required checks passed and zero skipped/not-run. Source: S08 AC-01..03, EC-01..10 and retained Wave 2 receipt.
2. The same reader resolves attributed acceptance-owner decisions separately for connector-code reuse, normalized-model reuse and full-runtime reuse; each cites measured benefits/costs and gaps. Every gap/patch has its destination, owner and effort basis. Source: S08 AC-01/02. The evaluator does not choose the adoption outcome.
3. The same reader checks independent resource absence or authorized hold/expiry/cost against the protected ownership ledger; default-off does not substitute for removal. Shared PostgreSQL, ADP/Insights state, shared connections and other tenants are preserved. Retained evidence uses current authorization. Source: S08 AC-03 and S02/S07 finalizer receipts.
4. The same reader verifies interrupted cleanup resumed and early failure/abort/expiry cleanup did not require successful S07/S08. Original failures/not-run history remains visible; no missing cleanup authority is reported as success. Source: S08 AC-03 and the canonical independent finalizer contract.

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
