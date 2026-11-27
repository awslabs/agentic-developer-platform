# GitHub Actions pipeline history: operator verification

This is the **AC-06 live procedure**, not evidence that a deployment or live
acceptance has occurred. Run it only after the code is reviewed and merged and
an immutable gateway, collector and frontend release is deployed to a registered
target. Keep target names, release receipts, actor identities, provider responses,
screenshots and manifest digests in an access-controlled operator report, not
in this public repository. Use an authorized GitHub App installation with
Actions-read access, one GitHub-only Product repository with at least two run
attempts, a second actor, a selected Project/cell and the existing optional
collector runtime. Do not create a PAT or request workflow-write access.

1. Privately record the exact release and source revision, Product/Project/cell,
   selected numeric repository and installation, two authorized actors, feature
   flags and a fixed UTC cutoff. Inventory pre-existing grants and test resources.
   Limit the exercise to two collections and 30 minutes. Do not provision a
   validation service. Use existing run history, or separately authorized
   disposable runs; never modify a production workflow just for this check.
2. With the App's independent read-only API access (not the broker), query the
   selected repository's Actions run list, each run-attempt detail and each
   attempt's jobs. Save the exact run/attempt/job IDs, names, SHA/ref, event,
   source status/conclusion, timestamps, HTML URLs, response pagination and
   response digests in the private report. Compare against an independently
   fetched GitLab and Jenkins fixture for the regression below. Never retain
   installation tokens in the report.
3. Grant scoped collection consent as the authorized Product actor, select
   **only GitHub**, refresh once with the fixed cutoff, and retain the job ID,
   receipt, sealed export and Parquet manifest/object digests. Compare original
   statuses and nulls with the independent API records. Check native raw, tool,
   CICDPipeline and CICDTask rows, then verify that each attempt appears once
   with `(connection, repository, run ID, attempt)` lineage in dataset, API and
   Product UI. Verify the attempt-qualified link opens the matching GitHub run.
   Skipped jobs need sealed evidence even if the pinned converter omits a task.
4. Repeat the same collection request once. Confirm the logical attempts and
   digest do not duplicate or change. If a callback or publication is interrupted,
   a pending/failed refresh must not advertise complete coverage; retry against
   the same admitted scope and confirm prior sealed attempts remain visible.
   Capture the observed failure and retry states rather than treating an
   unperformed interruption as a pass.
5. Revoke the collection grant/repository or Actions permission in separate,
   authorized negative checks. Also check flag-off, another tenant/Project/cell
   and the second actor without the grant. No foreign pipeline may be read or
   published; permission errors must not request a PAT, while rate/network
   errors must remain retryable and limit exhaustion must show incomplete
   coverage. Re-enable only the permissions/flags explicitly owned by this run.
6. Exercise GitLab-only and Jenkins-only selections and business-context v1
   with the same released API and UI. Compare response fields, pagination,
   source provenance and rendered rows to their independent provider oracles;
   Actions additions must not alter the earlier provider contracts. Feed the
   private observations to `modules/insights/scripts/verify_pipeline_release.py`
   and record each check's outcome, including AC-01..AC-06 and SCN-01..SCN-04.
7. Remove only run-owned disposable fixtures/grants; reconcile against the
   initial inventory and record any retained pre-existing evidence. Publish a
   private report with revision/release IDs, provider and manifest digests,
   negative checks, browser/API observations and cleanup. AC-06 remains open
   until its owner reviews this actual report; a local fixture or a ready PR
   is not live acceptance.
