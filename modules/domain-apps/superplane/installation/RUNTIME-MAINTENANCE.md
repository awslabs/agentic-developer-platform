# Paused runtime image maintenance

`python -m installation.runtime_maintenance` updates four existing domain objects
without replaying installation, Terraform or migration. Use an exact clean merged
source checkout, the selected installation operator, current environment document
and independently qualified resolved release lock. Reconstructed current settings
are inputs, not historical verification. The command creates a new receipt.

The closed change consists of the API primary image and existing source/release
environment values; the paused ScaledJob's `paid-worker` image; only the image
digest within `superplane-paid-worker-binding`'s `binding.json`; and
`SUPERPLANE_DOMAIN_SCHEMA_HEAD` within `superplane-paid-worker-config`. All other
configurable fields, identities, state, TLS references and launch fences remain.

For an API update that retains an independently sourced worker, add
`--retain-worker` when creating the plan. Keep the worker's actual build revision
in the release lock. The selected immutable worker image must already be installed,
its binding must match the selected installation, and its maintained configuration
values (including schema head) must match the reviewed environment. This mode
preserves the worker image, exact binding bytes and all worker configuration. The
normal installation and maintenance defaults still require the worker's source to
match the release. API build-context and clean-checkout verification remain in force.

Source verification covers the API and any changed paid-worker image. It does not
require unchanged controller or monitor images to have been built from the new
maintenance source. A changed worker must match the exact selected source; a
retained worker remains bound to its recorded immutable image. Account, operator,
cluster, checkout and saved-object equality checks still run on plan and replay.

To enable the original issue agent's direct SkyPilot path, set
`direct_execution: true` in the reviewed environment and add `--direct-execution`
when planning. This composes with `--retain-worker`: the paused worker image,
binding and configuration remain unchanged. The API receives
`SUPERPLANE_DIRECT_EXECUTION_ENABLED=true`, the installed SkyPilot service URL,
`SUPERPLANE_DIRECT_SKYPILOT_TOKEN_FILE=/direct-skypilot/token`, and the management
API endpoint discovered by target preflight. The existing
`superplane-skypilot-auth` Secret's `token` key is projected read-only into only
the API container; no token value enters the plan or agent image. This is the
existing service credential, not the health-only credential.

The selected plan additionally permits changes to exactly the API environment,
volume and mount lists for this projection. All original entries are preserved;
an incompatible existing projection refuses. Replay recomputes the exact change
and JSON Patch tests the original lists before replacement. Actual serving pods
must have the reviewed configuration and token projection as well as the selected
image. This does not enable the paid-worker dispatch flag or unpause KEDA.
`SUPERPLANE_MANAGEMENT_ONLY` also remains unchanged; compatible API code admits
only the direct issue routes under its separate setting. Existing NetworkPolicy
already permits the authenticated SkyPilot proxy on TCP 46581 to installation-owned
pods in its namespace (the service exposes 46580); this option does not widen or
rewrite networking. The operator still verifies actual service connectivity before
running a workload.

For example, use `--plan --retain-worker --direct-execution` with the same
environment/release-lock/output arguments below. Keep the retained worker's actual
source revision and digest in that release lock. As with worker selections, the
direct-execution option is plan-only; apply and observation reuse the saved plan.
This rollout verifies configuration and readiness, not a GPU launch or CUDA result.

Optionally include `--worker-active-deadline-seconds` when creating the same plan.
The value must equal the reviewed environment's `paid_worker.active_deadline_seconds`
and satisfy its mode-specific bounds. The maintained worker projection supplies the
value; only the existing ScaledJob `spec.jobTargetRef.activeDeadlineSeconds` field
changes. Without this option the current deadline is preserved. Both selections
are bound into the saved plan and its digest; apply, observation and lock recovery
use those saved selections without repeating the plan-only flags. Existing worker
Jobs must already be terminal; the option does not alter a running Job's deadline.

First complete any required real schema migration through its existing owner.
The maintained `Installer.migrate()` primitive runs only its exact run-ID Job
under the native installation lock, using the scoped migration Secret and selected
image/head. It does not require or imply a whole installation or bootstrap run.
Its finite pod retains NetworkPolicy labels but remains explicitly unready for
the API Service; Job completion still follows the main process's terminal exit.
Record actual migration observations in a new schema-maintenance receipt. The
runtime maintenance plan and apply use the existing read-only
`app.installation database` command inside an owned API pod to require the actual
target database/schema/head. A changed release lock or worker setting cannot
substitute for that migration. The schema is checked again after runtime rollout.

The recovery transport image is preserved by default. To replace it with the same
selected API image, first independently qualify that image's transport routes and
existing TLS/CA behavior. Pass `--transport-mode matched-api` and the actual private
evidence digest through `--transport-qualification-sha256`. This is an operator
evidence reference; the command does not perform or replace that qualification.

From the Superplane module directory, prepare a read-only saved plan:

```bash
python -m installation.runtime_maintenance \
  --environment "$MAINTENANCE_ENVIRONMENT" \
  --release-lock "$MAINTENANCE_RELEASE_LOCK" \
  --output "$MAINTENANCE_OUTPUT" --plan
```

Review private `maintenance-plan.json` and its reported SHA-256. Before/after
objects bind their UID, installation owner and every configurable field, excluding
only Kubernetes bookkeeping/status. Do not publish this private configuration.
The Deployment controller's root `deployment.kubernetes.io/revision` annotation
is bookkeeping; every pod annotation and other configurable annotation is retained.
Use a new output directory; an existing plan is never overwritten. Planning checks
account/operator/cluster/source, disabled dispatch including actual API pods,
paused KEDA and terminal worker Jobs/pods. Exact ECR manifest bytes bind requested
image digests to their unique linux/amd64 platform digests. No cluster mutation or
installation lock occurs during planning.

After authorization of the exact saved plan, apply it:

```bash
python -m installation.runtime_maintenance \
  --environment "$MAINTENANCE_ENVIRONMENT" \
  --release-lock "$MAINTENANCE_RELEASE_LOCK" \
  --output "$MAINTENANCE_OUTPUT" --apply \
  --approved-plan-sha256 "$MAINTENANCE_PLAN_SHA256"
```

Application takes the native conditional S3 Installer lock. Before every write it
rechecks all four objects and quiescence. JSON Patch tests the live UID,
resourceVersion, owner and replaced values without SSA force. The resourceVersion
is selected after rechecking saved configurable state, allowing server status
bookkeeping without allowing configuration drift. Worker/config/binding change before
API rollout. Actual API/transport image IDs must match the requested or verified
platform digest; pod identity follows Deployment and ReplicaSet ownership.
Terminal finite Job pods and explicitly unready probes are excluded; a potentially
serving foreign owner refuses. Dispatch and KEDA remain disabled.

A timeout or lost response retains the native lock and pre-write intent. Use
`--observe` with the same inputs and approved plan digest to inspect objects as
`previous` or `desired`; a third state refuses. Observation neither claims
completion nor releases the lock. After verifying the recorded process and children
have stopped, use `--recover-lock --confirm-stopped "$MAINTENANCE_RUN_ID"` with the
same inputs/digest for ordinary Installer lock recovery. A subsequent `--apply`
observes exact already-applied objects without resending their writes and finishes
only remaining work. Unrelated changes require investigation and a fresh plan.

`runtime-maintenance-complete` establishes only this paused maintenance. It does
not invent migration/bootstrap history or whole-installation readiness. Shared
Gateway/Harness bindings/releases, provider enrollment renewal, authenticated
runtime verification, native recovery and activation remain separate owner gates.
Use the [shared binding owner procedure](../infra/shared-operation-authority/BINDING-MAINTENANCE.md)
for its isolated Terraform saved plan and exact-digest ConfigMap maintenance.

## Add management namespace execution to an existing installation

Use the same maintenance command with `--management-setup --retain-worker`.
Prepare the optional `management_workspace` and `credential_controller` environment
inputs described in [management namespace setup](MANAGEMENT-WORKSPACE-NODES.md).
The selected release must independently qualify both the API and executor build
contexts: the executor image runs the credential registration Job and controller.
Keep the installed worker's actual image/source and the existing recovery sidecar.
Prepare IAM actors/trust, EKS entries, admission, delegation RBAC, database Secrets
and projection Secrets through their existing owners first. This option verifies
the projection UIDs and never creates, replaces or prints credential Secrets.

Add management-bound profiles to the existing profile document. Existing tenants,
workspace settings and dedicated profile entries must remain unchanged. The saved
plan includes the new immutable profile/config maps, credential ServiceAccount and
NetworkPolicy, issuer Node grants, registration Job and credential controller.
Already-existing exact foundations remain unchanged. The API gains only the
reviewed management/profile mounts and settings alongside its normal image update.

```sh
python -m installation.runtime_maintenance \
  --environment "$MAINTENANCE_ENVIRONMENT" \
  --release-lock "$MAINTENANCE_RELEASE_LOCK" \
  --output "$MAINTENANCE_OUTPUT" \
  --plan --retain-worker --management-setup --direct-execution
```

Review the ordinary saved plan and apply with the existing `--apply
--approved-plan-sha256` command above. Under the same installation lock, the
operation creates only the selected foundations, waits for the maintained
`--register-management` Job, verifies the credential-controller rollout, then
updates the API. Worker image, binding, configuration, pause and recovery sidecar
stay unchanged. It does not run Terraform, migrations, platform installation,
workspace creation or a GPU launch. Existing `--observe` and `--recover-lock`
commands use the same receipt, including partial management setup effects.

After completion, register the Product workspace through the normal CLI/UI and
verify its projected credential and actual workload execution separately.
