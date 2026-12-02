# Recover a completed deployment after a lost worker report

An operations worker can finish a deployment but lose its final report. The
flow can then show a failed story even though the provider workflow succeeded.
An owner can reconcile that completed work using the existing flow controls:

1. Read the current accepted plan and the failed story's attempt. Independently
   verify the deployed release and the evidence for every accepted criterion.
2. Send `POST /orchestration/flows/{flow_id}/external-completion/preview` with
   the node, plan version/hash, attempt, source and workflow revisions, workflow
   run/attempt, successful required job IDs, criterion evidence and release
   evidence. Use the request schema in `external_completion.py`.
3. Review the returned provider proof. Send the same request to
   `external-completion/accept`, adding the preview's `expected_snapshot`.
4. Read back the owner decision, story state and release settlement. A changed
   snapshot requires a fresh preview and evidence review.

For a missing worker terminal report, the engine requires its own matching
results failure decision, a concluded execution and the exact released worker
claim. A pending native deployment must match the accepted release, repository,
source, workflow run and lease generation. Its provider workflow must have
succeeded, all jobs must have finished and every required job must have passed.
Unrelated pending effects, publication in progress and changed ownership prevent
acceptance.

Acceptance records the owner's evidence separately from the worker history,
marks the story passed and atomically settles the matching native dispatch and
deployment lease. The missing worker report remains missing; no deployment is
replayed and no attempt or budget limit changes. This control does not replace
live product acceptance or establish credentials for connected services.
