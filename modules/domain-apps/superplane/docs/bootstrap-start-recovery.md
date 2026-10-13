# Recover an original bootstrap before mutations

This path retries one stopped `bootstrap-workspace` operation for an existing-account
managed dedicated workspace with owned networking and public management access.
It preserves the completed infrastructure and all original admission history.
It is limited to the original worker source and image pinned in
`modules/gateway/src/shared/domain_bootstrap_boundary.py`. Other images require
independent source review and qualification; missing files are not a start proof.

Keep API dispatch and KEDA paused only after useful execution stops. Under the
maintained Installer lock, `installation.bootstrap_recovery.collect` verifies the
owner identity, enrolled provider, original installation, original Kubernetes pod
audit, exact image source hashes and its immutable workspace policy. `record` defaults
to check-only. Publication uses a conditional create in protected authority storage;
it cannot overwrite a previous record. Evidence expires in one hour. Publish only
when compatible runtimes and fresh recovery decision are ready, after all original
execution deadlines plus the 900-second session guard. Retain the receipt.

Deploy Harness schema 16 and domain revision `054_unstarted_bootstrap` with compatible
Gateway/scheduler, API and paid worker in coordinated maintenance. Match packaged
sources and installed worker bindings, rotate the workspace provider binding through
the supported owner path, validate it, then verify every serving process before
activation. Downgrades refuse while bootstrap retry history exists. Never replay
an already applied infrastructure plan to reload configuration.

The original requester uses the authenticated workspace API:

1. `POST /workspaces/{id}/bootstrap-recovery/review` with the current operation
   version and a new idempotency key.
2. The original selected human makes `bootstrap-recovery/decision` for that exact
   ticket and plan digest.
3. `bootstrap-recovery/resume` submits the decision to Gateway. Gateway reads protected
   source evidence, grant mappings, session issuance audits and domain journals itself.
   Any bootstrap authority (including revoked records), reservation, membership,
   network effect or bootstrap output artifact refuses this scope.
4. Reenable ordinary dispatch and workers through maintained installation maintenance.
   The replacement call consumes an immutable linked receipt and separate private
   scratch. The original operation, approval, attempt count/ceiling and files remain;
   normal acquisition consumes its next existing attempt. No Terraform apply runs.

The receipt binds the exact completed apply artifact. Its age does not invalidate
this freshly authorized retry of the original bootstrap, but artifact identity,
source admission, current execution authority and all bootstrap prerequisites are
still checked. No artifact timestamp or original approval is changed.

The failed source's underlying cause may be unknown. This recovery authorizes a
bounded retry, not a diagnosis. Bounded exception-chain diagnostics expose types
and frames without messages or locals. Failed command output stays only in private
worker files. Inspect genuine failures before any further recovery. Completion still
requires real bootstrap registration, current provider validation, and browser
readiness across load, reload and reentry.
