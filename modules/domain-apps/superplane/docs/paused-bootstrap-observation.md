# Observe a failed bootstrap while paid workers remain paused

The normal dispatcher and ScaledJob share admission activation. After a bootstrap
worker stops, keeping them paused also prevents a native recovery observer from
closing its expired lease. The bounded path below publishes one recovery task and
runs one observer Job without enabling either paid admission or the ScaledJob.
It uses the ordinary Gateway workload bootstrap, fresh recovery scope and
`recover_lifecycle`; it never imports an expired worker credential or edits the
operation projection directly.

Install compatible Gateway, API and worker sources through normal review, CI,
image qualification and saved runtime maintenance. Gateway must understand the
paired `expected_version`/`expected_fence` dispatch guards, and the worker image
must contain `superplane_executor.observation_only`. Keep the current worker
binding consistent in the API and every Gateway process. A source checkout is
not an installed-image qualification.

1. Observe the original worker termination, operation version and expired fence.
   Through the ordinary authenticated workspace API, the original human requester
   posts `/workspaces/{workspace_id}/bootstrap-recovery/observe` with those exact
   `expected_version` and `expected_fence`. Gateway's original deterministic
   dispatch identity is the idempotency boundary. Only
   an existing bootstrap admission can be selected. The producer verifies its
   domain registration and retained budget; Gateway rechecks the original humans
   and fence under its existing operation lock. This is an observation request,
   not a new paid decision. Dispatch remains disabled.
   If all five ordinary recovery delivery windows expired while the launcher was
   paused, this guarded request may use one additional deterministic observer
   slot for the same source fence. It retains every expired mapping and cannot
   increase paid attempts, renew an active recovery claim or reset accounting.
   Repeated requests return that same invocation. An expired observer slot
   refuses; it is not an automatic renewal loop. Unguarded scheduler requests and
   execution requests cannot allocate it.
2. Retain the exact native response privately. A lost response requires inspection
   of the original deterministic dispatch mapping; do not publish a different
   task. This does not acknowledge or remove any queue message.
3. Under the existing Installer owner lock, use
   `installation.bootstrap_observer.plan` with that response, a new 24-hex-character
   attempt ID, and the reviewed image/source qualification SHA256. Review the
   exact Job and its temporary NetworkPolicy before `apply`. It derives from the installed paused worker,
   preserves its image, entrypoint, role, network identity, policy and database mounts,
   mounts retained lifecycle state read-only, and adds an exact recovery-only
   selector. It has one pod, no retry and a ten-minute maximum lifetime. It
   changes neither the API nor ScaledJob, and does not join the API Service.
   The v2 plan creates the NetworkPolicy before the Job, using the existing
   reviewed native egress rules and a selector containing both the installation
   and this observer's unique attempt label. Ordinary workers remain covered by
   their preparation deny policy. No ingress is granted. Both create intents and
   returned UIDs are recorded; neither create can be replayed after an uncertain
   response. Old v1 plans must not be applied with this entrypoint.
   If the paused queue also contains another operation's deliveries, the native
   `expired_delivery.maintain` selection may defer at most four exact recorded
   body SHA-256 values from the same domain organization for at most 300 seconds.
   This option requires `immediate_invocation_id` and is retained in its owner
   receipt. It preserves those messages and every operation/grant; the original
   operation identity still exclusively controls acknowledgement proof/deletion.
   Check a complete bounded queue census before creating the one observer Job.
   An incomplete census requires another reviewed finite maintenance pass, not
   an observer restart or an unproved queue deletion. Visibility expires normally;
   no message or authority is recreated during restoration.
4. The worker rejects execution or foreign messages before requesting a run
   credential. It repeats that check before entering the authenticated recovery
   branch. A rejected message remains subject to ordinary delivery expiry; it is
   never treated as obsolete or acknowledged. Investigate such a result before
   preparing another bounded observer. No recovery session can call `/lease` or
   the paid provider-session route.
5. Read the native recovery claim, call disposition, accounting, settlement
   delivery and closed lease independently. An unknown result retains the budget
   and all original journals. A completed Job alone proves neither a usable
   workspace nor eligibility for later cleanup/retry. No attempt is added and no
   original Terraform apply or `/resume` is repeated.
6. `observe` retains the original Job/Pod UIDs and terminal state. `teardown`
   first removes the exact recorded NetworkPolicy, then removes only that terminal
   Job, both with UID/resourceVersion preconditions, using foreground pod deletion.
   `verify_absence` independently proves the policy, Job and pods absent,
   including after a lost deletion response; repeat absence reads, never an
   uncertain delete. Retain the native settlement and evidence. A lost create
   remains unresolved until its exact identity is independently established;
   `apply` cannot replay it. Preserve the ordinary owner-lock recovery protocol.
   If policy creation completed but Job creation failed, `abandon_uncreated_job`
   can remove the recorded policy only after proving the exact Job and every
   attempt-labelled pod absent, with the original owner lock and unchanged paid
   runtime. For a lost policy-create response it reconciles the original create
   intent against the exact live scope and any previously captured UID, records
   the readback UID for teardown only, and refuses drift. No Job can be started
   from that reconciliation. None of these cleanup results
   establishes native operation closure or authorizes a new observation request.

Fresh original-source/expiry/grant cleanup qualification and the original human's
native recovery decision remain separate gates before any later paid execution.
The observer needs the existing producer dispatch and worker recovery grants;
it introduces no IAM policy, Kubernetes administrator grant or provider session
export.

## Observe a retained lifecycle operation by its original identity

The same bounded observer also supports
`POST /workspaces/{workspace_id}/lifecycle-recovery/{operation_id}/observe` with
only `expected_version` and `expected_fence`. This selects the exact original
admission rather than substituting the workspace's current provisioning operation.
The authenticated caller must still be its original human requester with current
workspace provisioning authority. The only supported admitted phases are
`apply-infrastructure`, `bootstrap-workspace` and `prepare-partial-apply`, each with
its original lifecycle runtime digest and single matching execution descriptor.
Other phases are refused. Cancelled registered controllers use the limited case below.

Full apply and bootstrap operations must retain the workspace's current native
registration. A noncurrent `prepare-partial-apply` operation must instead pass
the existing immutable preparation registration, which reconstructs its exact
request and original paid source from shared admissions and owner evidence. That
source must still own the provisioning workspace; no caller can supply or change
the linkage. Foreign, unregistered or superseded full-apply operations are refused.
The existing `/bootstrap-recovery/observe` route continues to select only the
workspace's current bootstrap.

Publication, the single selector Job, observation and teardown follow steps 1–6
above. The new selector introduces no recovery outcome or authority: the existing
native engine can refuse missing phase evidence, defer an uncertain observation,
or leave an unstarted operation retryable. For example, a partial-apply preparation
with a started call and no immutable proposal is still refused by lifecycle
recovery. A successful API response is only a pending dispatch receipt, and a
terminal observer Job is not proof that the operation or its lease closed.
Independently inspect the native result before planning any further action;
never execute, cancel, release a budget or rewrite a journal by inference.

### Closing retained ancillary preparations

An interrupted `prepare-partial-apply` can outlive its original apply. Recovery
validates this historical linkage separately from execution: the original apply
must be `unknown`, exactly one version after the registered source, with its
matching closed recovery claim and acknowledged immutable `unknown`/`retain`
receipt. The domain ledger must have accepted that exact receipt and still retain
the original approved envelope. Immutable owner evidence reconstructs the same
preparation recipe, including allocation, original artifact, source version/fence,
requester and runtime limits. The workspace must still belong to that original
apply. This historical reader grants no execution or provider credential and does
not alter original admission, budget, retry history or workspace projection.

For an ancillary preparation with no provider call:

1. Publish one exact lifecycle observation using the original authenticated human
   and the current version/fence while paid dispatch remains paused. Native
   recovery releases its expired held lease if ordinary attempts remain; `retried`
   means the lease is now unheld, not that provider execution ran.
2. Read the resulting version and fence. Submit
   `POST /workspaces/{workspace_id}/lifecycle-recovery/{operation_id}/cancel-unstarted-preparation`
   with exactly `expected_version` and `expected_fence`.
3. The original-human service refuses a held lease, any provider call, artifact,
   lifecycle effect, allocation resource, changed registration or budget. It uses
   native cancellation and settlement to close this preparation. Native outbox
   classification releases only a proven undispatched preparation reservation;
   claimed or delivered work retains its zero-spend reservation.
4. Verify `cancelled`, closed lease, zero provider calls and unchanged original
   apply/budget. On response loss, repeat only the same cancellation selector; its
   recorded deterministic reason binds reconciliation to that exact cancellation.

For the single interrupted preparation intent, keep the same original operation
and use the observation route. Its fresh service-held recovery claim validates
exactly one original intended (or unresolved unknown) call and its allowed audit,
with no provider reference, provider retry, immutable proposal, lifecycle effect
or resource inventory under the preparation allocation. It never invokes the
planner or original apply. The shared engine keeps its normal finite observation
backoff and limit; inconclusive reads then settle the ancillary operation as
`unknown` with retained budget. Its immutable accounting explicitly reports that
no proposal or provider absence was proven and the original apply was unchanged.

Finish only after the preparation lease is closed and its exact settlement is
acknowledged by the domain ledger. Independently re-read operation count,
workspace current operation, source receipt, original reservation, provider
history and outbox. An `unknown` preparation is not evidence that infrastructure
was deleted or that a workspace is ready. Ordinary native recovery decisions and
all paused worker, dispatch and budget boundaries remain in force.


## Observe a cancelled registered controller operation

The original human requester can use
`POST /workspaces/{workspace_id}/lifecycle-recovery/{operation_id}/observe`
with the exact `expected_version` and `expected_fence` while dispatch is paused.
This uses the same bounded observer and Gateway recovery checks above. It accepts
only a cancelled registered controller admission with an expired held lease,
unchanged current cluster binding and budget, and no provider call intents or
allocation resources. It grants no launch or provider execution authority.
The receipt selects `cancelled-registered-controller`; the installer requires the
installed worker's `native-controller` mode and no lifecycle state mount for this
case. Image, entrypoint, identity and other mounts remain unchanged. Inspect the
native recovery result and normal settlement independently before activation;
the observation response alone does not establish operation closure.
