# Workspace bootstrap progress

Workspace creation and workspace details show the existing deployment phases with
nine bootstrap substages: worker/cluster verification, access preparation,
prerequisites, component installation, controller readiness, isolation,
temporary-access removal, registration, and final readiness verification.

Each recorded substage shows its actual state, start/end timestamps and elapsed
time. Access preparation also shows the number of verified items out of the current plan's total. The UI
refreshes every five seconds, identifies the last recorded update and shows
expired execution or stale observations without a running indicator. A previous
attempt is labeled explicitly. No percentage or completed step is inferred from
elapsed time; missing timings remain absent.

A current running substage with no durable observation for ninety seconds shows
the observation age, last reported stage and last completed substage, even when
workspace API polling still succeeds. This means the worker has not reported a
new result; it does not invent a timeout or failure cause. A fresh observation
clears the warning. Previous attempts, expired execution and recorded failures
retain their own status instead of being described as a silent current worker.

The existing workspace GET route returns optional `substeps`,
`current_substep`, `last_progress_at`, `execution_expires_at` and
`bootstrap_attempt` fields. Older responses remain supported. These observations
are stored in the separate `observation_json` column on the authority journal row.
Migration `059_bootstrap_progress` adds that bounded column without changing
`progress_json`, plan bytes, native cleanup proof hashes or ownership markers.
There is no new public mutation route or IAM grant. Older
workers lack detailed timestamps and the UI presents that absence honestly.

The journal retains the first stopped stage while failure cleanup runs. A
current reservation wins over historical timestamps when the API selects an
attempt. Registration proves the preceding bootstrap gates; the final milestone
also requires a successful provisioning operation and a Healthy controller
heartbeat no older than five minutes. Current workspace health remains a separate
reading and may change after provisioning.

Bootstrap timing includes bounded counters for actor/cluster verification, grant
inventories, EKS reads, authorization, SQL and command work. Nested durations are
inclusive and must not be added together as wall-clock time. The journal is
updated at stage transitions, alongside existing durable grant writes, and on the
owning thread at observation boundaries after thirty seconds. It is not a
background heartbeat and cannot promise updates during a blocked provider call.
Metric keys are fixed and carry no command arguments, provider responses,
credentials or exception text. Failure to publish telemetry cannot replace the
original error or prevent teardown.

Grant inventories reuse one reader selection only inside each finite read batch.
Fresh paginated registrar-policy reads bracket the batch and must agree, including
scope and association identity. Full actor, grant, additive-policy and immutable
identity checks remain. Grant mutations retain their durable ordering and reverse
dependency cleanup. Controller SubjectAccessReviews use the scoped SDK with exact
subjects and resource attributes; up to four independent reads overlap while the
caller retains its reservation fence.

Validation includes the complete managed-bootstrap synthetic call-count budget,
concurrent policy-change refusal, first-failure and generation selection tests,
real PostgreSQL claim selection, and the maintained onboarding browser checks at
360px and 1280px. Fixture timings and test success do not establish live workspace
readiness or a production ten-minute guarantee. The ten-minute execution target
must be measured from the admitted native attempt through verified readiness,
including queue/startup and temporary-access teardown.

Apply the additive migration before starting the new worker, and deploy compatible
API, worker and frontend releases through normal installation
ownership and source/CI gates. These changes do not resume paused workers, change
budgets or replace a native recovery decision. Existing completed cleanup must
not be replayed to test the progress screen.
