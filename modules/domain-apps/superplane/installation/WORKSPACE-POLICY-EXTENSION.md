# Add one workspace policy to a paused installation

`python -m installation.workspace_policy_extension` adds exactly one new
workspace-specific lifecycle policy. It creates a new immutable ConfigMap, then
changes the still-paused worker's policy reference and the API's policy reference
and digest annotation. Existing tenant/workspace policies, prior ConfigMaps,
durable state, images, bindings, IAM and admission remain unchanged.

Run from a clean reviewed checkout using the original installation operator.
Use the actual completed paused runtime-maintenance receipt, current environment,
and qualified release lock. A subsequent extension can use this command's completed
receipt and `next-environment.json`. The maintenance command source is separately
pinned in its plan; it need not pretend to be the installed runtime's build source.
The release's actual API/worker images and source metadata must already be installed.
An API release with independently qualified retained worker provenance is supported.

Prepare the entire candidate lifecycle JSON by adding only the policy for the
workspace derived from the original organization and create-request UUID. Its
credentials, target region, budget/runtime configuration, retained key and actor
identities must come from their independently reviewed native owners. This command
does not create those dependencies or a provider authority.

```bash
python -m installation.workspace_policy_extension \
  --environment "$CURRENT_ENVIRONMENT" --release-lock "$CURRENT_RELEASE" \
  --installed-receipt "$CURRENT_PAUSED_RECEIPT" \
  --policy-json "$CANDIDATE_POLICY" \
  --request-id "$CREATE_REQUEST_ID" --workspace-id "$WORKSPACE_ID" \
  --configmap-name "$NEW_IMMUTABLE_CONFIGMAP" \
  --output "$NEW_PRIVATE_EXTENSION_DIRECTORY" --plan
```

Planning performs reads and private local evidence writes. It refuses an existing
output/ConfigMap, changed source or owner, nonterminal paid workers, unknown policy
consumers, changed binding, or unbound/unretained state. The authenticated prepared
Gateway proof must establish shared quiescence. A paused launcher with a closed or
unknown outstanding native operation is insufficient: the original operation must
first reach its supported native closure. Static binding/IAM observation cannot
replace that preparation decision. All original object UIDs and
configurable fields, original receipt hash, source revision, binding digest, retained
volume identities, schema and image manifest digests are bound into
`policy-extension-plan.json`. The candidate is also parsed by the actual API and
worker packages; the latter runs as an unprivileged, network-disabled local
container with no mounts or credential input. This schema check does not qualify
workspace execution or substitute for a compatible regional worker build. Review
that exact plan file and its reported digest.

If another stopped operation still prevents native preparation, the optional
`--publish-only` planning flag prepares only creation of the new immutable
ConfigMap. Apply that exact publication plan with the ordinary `--apply` command
below. Publication uses the same source, original installation receipt, owner
lock, local binding identity, retained state, image/schema checks and complete
consumer census. It requires every original runtime projection and reference to
remain unchanged and refuses any live reference to the candidate ConfigMap.
It deliberately does not request a prepared Gateway proof: an unreferenced data
object conveys no worker authority and does not settle an outstanding operation.
Its plan kind is `workspace-policy-publication-command-v1`; the embedded extension
describes the possible later change but publication never executes its patches.

Successful publication verifies the unchanged original serving policy and produces
`workspace-policy-published-unconsumed` and `policy-publication-bundle.json` after
lock release. It does not produce a next environment or a recovery extension
bundle. **Publication is not admission readiness**, native closure, activation,
or a completed policy switch. Do not use its receipt as a completed runtime receipt.

When native preparation is available, run a **new full plan** in a new output
directory using the then-current completed runtime receipt/environment/release,
the exact same candidate inputs, and
`--publication-bundle "$PUBLICATION_DIRECTORY/policy-publication-bundle.json"`.
Do not supply `--publish-only` for this plan. The command checks the published
bytes, original owner, recorded UID, unlocked completion bundle and lack of live
consumers, then performs the full fresh prepared-proof and runtime qualification.
Its later apply adopts that exact ConfigMap without creating it again. Publication
never substitutes for the protected preparation or admission decision. A replaced
or missing published object, changed bundle or different workspace is refused.

```bash
python -m installation.workspace_policy_extension \
  --environment "$CURRENT_ENVIRONMENT" --release-lock "$CURRENT_RELEASE" \
  --output "$NEW_PRIVATE_EXTENSION_DIRECTORY" --apply \
  --approved-plan-sha256 "$REVIEWED_COMMAND_SHA256"
```

Application uses the original conditional S3 installation lock. Each effect repeats
source/receipt, protected binding, retained storage and paused-runtime checks.
Create/patch intent is journaled before sending; JSON Patch includes UID,
resourceVersion and old-value preconditions. The old policy remains available to
historical terminal Jobs. Worker launch and API dispatch remain paused throughout.

Completion requires all API replicas to be settled and every serving pod to use
the pinned image, new mounted policy bytes, original binding, source and release.
The database schema and original retained volume are checked independently.
`workspace-policy-extension-complete`, `next-environment.json`, and the recovery
consumer's `policy-extension-bundle.json` are produced only after verification;
the bundle is published after native lock release. They prove paused configuration
maintenance, not workspace admission, readiness or spending approval.

After an interruption, use `--observe` with the same inputs and approved digest.
It classifies exact objects as previous/desired and refuses a third state; it
neither releases the lock nor claims completion. Verify the recorded installer and
its children have stopped, then use `--recover-lock --confirm-stopped "$RUN_ID"`
with that same digest for ordinary original-owner lock recovery. Apply can then
continue from the recorded exact state without re-sending completed creates or
patches. Lost responses, replaced UIDs, source/binding drift and failed verification
never become success. No automatic rollback, policy deletion or lock stealing is
provided. Any later removal uses a separately reviewed owner procedure.

The same observation and lock-recovery commands work for an interrupted
publication. They retain its create-only scope: even a recovered publication
cannot patch a consumer. A lost successful create response is reconciled against
the recorded intent and exact live immutable object. Publication verification
failure retains the lock and does not publish a consumable completion bundle.

Provider enrollment, current original-user validation, exact native plan decisions,
budget reservations, activation and fresh healthy heartbeat remain separate normal
steps. Preserve their gates; this command does not authorize paid-worker resumption.

## Admit one additional Product AWS account

For an existing-cluster registration in an already permitted region, the same
saved-plan command accepts `--target-account "$AWS_ACCOUNT_ID"` at planning time.
The candidate must append exactly that account to the tenant's
`permitted_target_accounts` and add exactly its Product AWS credential reference
(UUID ID, `aws` service and label). Existing regions, modes, tenant settings,
workspace policies and references must remain identical. The request/workspace
UUID pair scopes this maintenance operation; it does not create the registered
workspace. Registration still creates its own canonical row after live checks.

This mode retains the ordinary completed receipt, native preparation, immutable
ConfigMap, conditional owner lock, paused-worker and actual rollout checks. It
neither grants AWS permissions nor registers or activates a cluster. The saved
plan records the selected account; apply and recovery take that selection only
from the reviewed plan. Without the flag, only one new workspace policy remains
permitted. Include the resulting `next-environment.json` in subsequent installer
configuration so a later deployment preserves the account addition.
