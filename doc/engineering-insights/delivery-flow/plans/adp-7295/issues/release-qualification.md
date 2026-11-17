## The problem in plain terms

Individual components can pass tests while the user still cannot refresh and read real pipeline history.

**The fix in one line:** Complete one bounded live user journey and fix its in-scope defects before accepting the release.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner through build → integrate → verify; Product owner accepts W3 evidence.
- **Completion boundary:** Compatible deployed release with required live evidence and owned cleanup; W3 evaluation is an independent run-only check afterward.
- **Depends on:** [#10161](https://github.com/aws-e/adp/issues/10161) and all earlier accepted waves.
- **Scope:** Focused integration/browser qualification and operating handoff. No new providers, 48-hour campaign, performance study, requirements/test lineage or reopening the completed POC.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; established Insights/Gateway modules; no new catalog identity required for this verification |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Live checks must not mutate shared source history or silently expand grants. Use only accepted source scopes and owned fixtures. Reuse the runtime rather than deploying for each assertion. Preserve native connections and retained resources; cleanup failure remains incomplete.

## Design

**Starting point:** Earlier stories deliver one small `modules/insights/scripts/verify_pipeline_release.py` with collection and dataset stages plus a browser case. Extend its `--stage product` and optional all-stage invocation; do not wrap the old POC campaign machinery.

**Planned files:** that verification script, focused browser scenario, test fixture/schema helpers only where needed, and `doc/engineering-insights/` operating/results documentation. In-scope runtime/UI defects are corrected with their original owning stories; no unrelated platform repair program.

Use private configuration for the accepted Product/Project, native GitLab repository, Jenkins job, fixed window, runtime/image/schema revisions and two scoped actors. Capture an independent source oracle directly from the selected providers through authorized native access. Freeze observed records/revisions for comparison; never compute expected values using the converter/query being tested. Reconcile source → sealed normalized record → published dataset → actual API → browser.

Exercise an actual logged-in user Refresh, durable automatic pickup/publication, pagination and native links; then repeat the logical request. Run one bounded restart/recovery check and real cross-Project denial/flag-off check, using earlier story procedures. Integration fixtures cover extra collision/fault combinations without creating more live environments. Poll observable terminal conditions within the existing deadline.

Output a private structured report with schema/version, phase counts, each check's expected/observed values, source/requirements revisions, artifact digests and cleanup disposition. Public handoff includes sanitized result summaries and exact runnable commands; keep secrets, deployment IDs/URLs and raw private evidence out of public docs. Proposed invocation remains `python3 modules/insights/scripts/verify_pipeline_release.py --stage product --config PRIVATE_CONFIG --output PRIVATE_DIR`.

**Prerequisites:** actual compatible deployment and native user login/source grants; owner/operator supplies missing access. A required missing fixture is blocked/not-run with exact owner/action, never replaced by mocks and labelled live pass.

## Deployment

W3 readiness covers final compatible rollout and explicit native/live actions. Reuse verified automatic pipeline rollouts; manually redeploy only a component changed to fix a reproduced check. Confirm the target under the deployment guide. Restore temporary flag overrides and remove only run-owned fixtures/resources. Retain the accepted runtime and native connections according to the owner's selected final feature state.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: real Product member and accepted source pair/window; When: the user refreshes and browses live history | No per-job manual work; browser/API/dataset/source rows and values reconcile | Browser trace, real API key set, independent provider oracle and source→row mapping | Live / delivery owner |
| AC-02 | Given: completed refresh and pinned recovery boundary; When: the logical request is replayed and runtime restarts | Stable logical identity/count, no lost or duplicate visible records | Prior/new job receipts, snapshot pointers and count comparison | Live / delivery owner |
| AC-03 | Given: separate Project/actor and prior context; When: reads follow scope revocation or feature disable | No unauthorized source/dataset/UI data; explicit denial/disabled state | Real response/body, browser and workload readbacks | Live / delivery owner |
| AC-04 | Given: deployed API and frontend contract/fixtures; When: live keys/types and unavailable source fields are compared | Every declared field exists with matching types/nullability; no fixture-only fields or invented metrics | Enumerated live key/type contract report and source missing-field checks | Live / delivery owner |
| AC-05 | Given: recorded owned setup and overrides; When: checks finish and cleanup reconciles the initial inventory | Documented final runtime state; native connections/data retained; temporary owned work removed or explicitly retained | Cleanup/readback inventory and concise operating handoff | Live / operator |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01, AC-04 | Given: accepted live sources/login; When: actual browser refresh/read runs; Then: independently matching records/contract; Controls: fixed observed window, protected oracle, pinned revisions | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_product_journey | planned |
| SCN-02 | AC-02, AC-03 | Given: completed run and separate actor/Project; When: replay/restart/denial checks run; Then: stable dataset and no unauthorized read; Controls: scoped owned fixtures, fault barrier and bounded polling | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_product_recovery_and_denial | planned |
| SCN-03 | AC-05 | Given: recorded setup/overrides; When: cleanup finishes; Then: exact intended retained state, no orphaned temporary work; Controls: compare against initial ownership inventory | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_product_cleanup | planned |

This story builds/runs/fixes the checks; W3 evaluation only runs the finished procedure. Required fail/blocked/not-run or incomplete cleanup prevents closure. In-scope finding ownership remains here, with fixes assigned to the original component owner under the same accepted limits. Report completion of this release subset; the wider epic remains open.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
