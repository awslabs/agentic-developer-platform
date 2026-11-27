# Terraform-managed worker security rollout

Worker security configuration belongs to the reusable Terraform modules. Every
environment uses the same resources; account, region, cluster, queue, table and
API identifiers come from its provider/configuration. Runtime compatibility and
live acceptance in #5195 remain release requirements.

Preparation creates the bounded role, service account, registry entry, signing
material, TokenReview/RBAC and gateway/webhook permissions. It is an internal
step of a normal full installation, not the completed installation state.

## Normal installation

The canonical installer automatically prepares the protected runtime while new
Jobs are paused, checks the installed identities, image digests, gateway and
producer configuration, signing keys, queue and Kubernetes wiring, then enables
worker startup. It verifies the resulting state before reporting success.
Customers do not write a qualification file or run a separate activation command.

An incomplete worker stage fails the installation and retains its checkpoint for
diagnosis and resume. A deliberate operator maintenance pause and an explicit
gateway-only scope are preserved and reported as such. Neither is silently
presented as a newly completed full installation with runnable agents.

GitHub App registration and repository connection still follow infrastructure
deployment. They do not initialize the worker runtime. After those connections
and the normal Product/user configuration are complete, a repository event can
start an agent without another infrastructure activation step.

Basic hosted GitHub execution does not enable optional customer-account role
chaining. Long-duration token-renewal and full credential/control regression
remain maintainer acceptance tests for those capabilities. They are not manual
prerequisites for every customer's first worker startup.

## Ownership and deployment

| Configuration | Terraform owner |
| --- | --- |
| Worker identity, signing, registry and producer IAM | `modules/agent-factory/webhook-ingress/infra` |
| Gateway authority environment and rollout | Webhook ConfigMap `adp-worker-authority-config` and `terraform_data.worker_gateway_rollout` |
| Tick authority IAM and runtime configuration | `modules/gateway/infra`, consuming webhook-published resource identifiers |
| Legacy IAM attachment retirement and customer-source boundary | Webhook Terraform |
| Platform-owned EKS administrator entries | `platform/infra`, for each owning cluster state |

The gateway consumes the Terraform ConfigMap after its base ConfigMap. Terraform
restarts it when authority configuration changes and checks readiness before
updating worker launches. Activation refuses a gateway template that cannot read
this map and all four signing/service secret references, or whose referenced keys
are absent or empty. Signing secrets remain in the gateway namespace.

`deploy-all.sh` follows gateway-before-webhook ordering, then performs a second
Terraform pass for the gateway-owned tick authority policy once webhook resource
discovery is available, only when gateway is also in the resolved deployment
scope. It refreshes credentials and retains gateway upgrade context. This
bootstrap pass targets that policy; full gateway
plans retain its ownership. Preparation does not enable tick dispatch or its
legacy command bridge.

CLI deploy, CI plan, CI apply and imports share `scripts/terraform-webhook.sh`.
It loads module defaults followed by optional overlays:
`environments/<environment>/modules/webhook-ingress.tfvars` and `.tfvars.json`.
The wrapper requires an explicit environment and region. The auto-loaded module
file contains only portable defaults; dev settings (including concurrency and
adversarial infrastructure) live in the dev overlay. A fresh non-dev environment
keeps reserved concurrency and does not require the dev adversarial secret.
Upgrade precedence is module defaults, selected environment overlays, observed
live context, then explicitly requested inputs such as a release image.
Changes to the dev overlay obey the same deployment hold as infrastructure.
Other environment overlays do not trigger a default dev deployment. The backend
key is `<environment>/modules/webhook-ingress/terraform.tfstate`;
`ADP_STATE_REGION` supports centralized state storage. The default cluster is
`adp-<environment>-eks-cluster`; `eks_cluster_name` supports custom names. A new
environment never inherits a fallback dev cluster or state key.

Existing deployments must also retain the configuration discovered by
`platform/scripts/upgrade-state.py prepare` and the gateway ALB inputs used by
the canonical update path. A plan made only with portable defaults can propose
removing existing optional integrations, administrator entries or immutable ECR
encryption settings. Review the saved plan with the actual retained inputs.
The snapshot also retains a configured tick's queue, command-bridge table, KMS
key and existing tenant-secret scope. It matches selectors to webhook-owned
state and refuses missing, ambiguous or foreign-target evidence; an unwired tick
does not gain these integrations or authority activation through discovery.
Acknowledgement permissions are retained independently of queue/table wiring.
A policy without that optional grant leaves it disabled. An existing single
tenant-secret grant is copied exactly, including a narrower tenant/path pattern;
conditions, multiple scopes and other shapes that the Terraform input cannot
represent are refused instead of being dropped or broadened.
The legacy GitLab placeholder secret-version address uses a `removed` block with
`destroy=false`: setup/rotation owns its values, and migration must not remove an
existing version or alter its stages. The secret itself remains managed. This
requires Terraform 1.7 or later.

The saved-plan gate recognizes that exact GitLab version `forget` only when
the same target-account secret remains managed and unchanged in the plan.
Credential updates, deletion, replacement, other forgotten credentials, or a
missing/changed secret remain blocked. The ScaledJob carrier must use
create-before-delete in the same cluster and namespace; delete-first replacement
remains blocked. These checks recognize the migration shape, not release approval
or live preservation evidence.

## Run services (#5195 / #5513)

Protected workers can receive messages, change visibility, delete messages and
read attributes on their environment's agent input queue. These are fixed IAM
permissions shared by workers using the role, not permissions changed per task.
Other queues and queue sending/administration remain denied. This grants access
to the shared input queue; IAM does not restrict a consumer to an assigned message.
The protected runtime still uses gateway task delivery for its run binding and
durable acknowledgement records; these IAM grants do not change that protocol.
All direct S3 operations, including access to the run archive bucket, remain denied. The gateway receives
receive/change-visibility/delete on the task queue and PutObject on the archive
bucket's `runs/*` prefix. It selects the run/attempt path after authentication.
KEDA uses its own operator identity to poll queue depth. Shared Beads/Dolt S3
synchronization is unavailable to protected workers; they use GitHub task tracking.

The gateway's namespace Role also permits `get` on `batch/jobs` so bootstrap can
verify the controller Job's absolute lifetime for pause budgeting (#5205). Workers
receive no Kubernetes Job permission. A compatible gateway and worker must retain
this bound across bootstrap and credential renewal; missing lifecycle evidence
leaves pause unavailable. Applying RBAC alone does not establish live control
acceptance.

`ADP_RUN_TASKS_ENABLED` follows the authority activation flag; preparation leaves
it false and omits `ADP_RUN_TASK_QUEUE_URL`. Both archive bucket settings select
this environment's run-log bucket. `agent_door_service_url` selects a gateway-only
Door origin; its default is the existing in-cluster service. The Door key reuses
the gateway's existing `bedrockgateway-secrets/internal-api-key` reference.

Activation reads **AWSCURRENT of the webhook marker secret** and projects
it to `agent-run-services/marker-signing-key` in the gateway namespace. The normal
installer initializes the first key only after proving that the Terraform-owned
container has no credential history. It preserves an existing key and never
rotates one as a recovery shortcut. Empty, short and public placeholder values
refuse activation. The value is sensitive
Terraform state, so the protected backend remains part of the trusted platform.
Marker version changes trigger gateway rollout. The rollout helper verifies all
four gateway signing/service secret references and the names of their existing,
nonempty keys before restarting an active configuration. Kubernetes formats each
Secret response as nonempty key names only; no secret values reach the shell or
logs. Preparation does not check or require these keys. Worker pods receive none
of these shared signing/service keys.

The gateway and worker source must be deployed and verified before asserting
runtime readiness. A source merge or mocked-provider plan does not satisfy live
checks. Optional Door and customer-account capabilities require their own
runtime acceptance, including the all-cluster IAM/Kubernetes inventory when
customer-source access is selected.

## Internal startup stages

Normal full installs and updates use the automatic coordinator. It distinguishes
an unfinished initial setup from a deliberate pause on previously ready workers,
drains existing work, configures the protected runtime and verifies live
readiness before admitting new jobs. A failed startup can be resumed from its
checkpoint; a fixed release can also finish canonical configuration left
incomplete by the earlier release. Existing ready workers paused for maintenance
remain paused.

Partial maintenance retains the installed identity and does not complete a
worker migration. It must match the current Terraform role, service account and
rollout, then verify live Kubernetes admission and gateway mode. The saved-plan
gate continues to reject unrelated identity changes and protected-to-legacy
downgrades.

Use reviewed environment configuration and Terraform plans. Follow the
[canonical deployment guide](../adp-platform-deployment/deploy-with-agent.md)
for target confirmation and verification. No direct IAM attachment, SSM flag or
`kubectl set env` command is required.

| Stage | Webhook settings | Effect |
| --- | --- | --- |
| Prepare | `agent_authority_prepared=true`, `agent_authority_enabled=false` | Retain the protected infrastructure and existing launch selection/grants. |
| Quiesce | `agent_worker_admission_paused=true` | Stop new KEDA Jobs and preserve running Jobs. Reconcile legacy queued work and finish active work before changing authentication. |
| Configure | `agent_authority_enabled=true`, `agent_authority_runtime_ready=false`, `agent_authority_legacy_workers_drained=true`; keep admissions paused | Configure protected workers, gateway and producer before checking readiness. `agent_image` must pin a real digest in `agent_authority_worker_image_digests`. |
| Retire legacy access | Apply platform retirement after drain and the webhook-owned restricted policy/boundary; verify cluster access | Preserve the legacy role ARN while removing its old platform authority. |
| Optional customer-source access | After separate source-isolation checks, `agent_task_source_isolation_confirmed=true` | Enable gateway trust for customer-account role sessions only when that capability is configured. Basic hosted agents leave it disabled. |
| Admit | Verify installed runtime, identity, signing material, immutable images, queue and gateway/tick agreement; then `agent_authority_runtime_ready=true`, `agent_worker_admission_paused=false` | New Jobs use the restricted service account. Verify KEDA readiness before declaring completion. |

The matching gateway setting is `orchestration_agent_authority_enabled=true` in
its environment Terraform configuration. Separate
`orchestration_agent_authority_prepared=true` prepares IAM without dispatch.
Keep admissions paused while updating and verifying these deployment units.

Each producer derives `AGENT_AUTHORITY_ENABLED` and `ADP_WORK_CLAIMS_ENABLED`
from its same authority rollout input. The tick, gateway and webhook therefore
enable ownership tracking together with protected authority; there is no separate
work-claim switch to remember during setup. Keep the gateway environment's
`orchestration_agent_authority_enabled` aligned with webhook
`agent_authority_enabled`. The standard gateway release verification reads a
running gateway pod and the Lambda configuration and refuses completion if these
controls disagree within either runtime or across them. It does not activate
authority or resume flows to resolve a mismatch.

For platform-owned EKS entries, set `agent_legacy_worker_admin_retired=true` and
`agent_authority_legacy_workers_drained=true` in each owning platform state. The
protected worker is always excluded from the administrator set, including when
listed as deployer or extra administrator. Retirement also excludes the legacy
worker. This manages that state's entries; it does not discover/delete another
state's grants, arbitrary aws-auth mappings or implicit-creator access. Inventory
those paths and import unmanaged grants into their owning Terraform configuration
before reviewed retirement. Fresh environments have no historical administrator
attachment to adopt.

The retired source keeps its ARN, preserving customer trusts. Its boundary allows
only customer-account STS assumption, tags/source identity and caller identity;
platform-account chaining and other AWS actions are denied. Customer ExternalIds
remain caller-controlled. Gateway session policies still select accepted targets.

Terraform readiness, drain and isolation settings alone are not proof. Normal
installation computes basic worker readiness from live checks; the deeper
maintainer certification below covers optional customer-source capabilities.
Neither path may bypass required identity, signing, image or queue checks.
Terraform rejects incomplete configuration; IAM cannot make unsupported runtime
features work. Keep preparation enabled through rollback, pause admissions, and
reconcile in-flight work without restoring administrator access or downgrading
protected identities to shared-secret authentication.

Infrastructure workflows have separate deployment triggers and release controls.
Review them before publishing a rollout change. Offline tests do not certify a
live deployment.

## Verification

### Advanced maintainer certification and migration

This explicit path is retained for deep security qualification and optional
customer-source migration. It is not required for a normal installation or full
update. After the corresponding live qualification has been reviewed, the public
upgrade entrypoint can coordinate that cutover:

```bash
./deploy.sh --aws-profile customer --update --release <qualified-release> \
  --migrate-workers /private/qualification/worker-migration.json
```

The selected release must contain the migration helper. The evidence must cover
that exact source and the immutable gateway and worker images in the target
account. `--migrate-workers` requires the full guarded update; it cannot be
combined with `--skip-agents` or `--confirm-destructive`. The equivalent
`ADP_WORKER_MIGRATION_EVIDENCE` environment variable is available to the release
runner; its child still enters through `deploy.sh`.

The script stops the orchestration schedule, requires an empty legacy queue,
pauses the existing KEDA ScaledJob without deleting Jobs, and waits up to ten
minutes for KEDA acknowledgment and worker drain. Queue counts are checked again
before activation and admission. Pending work is never purged or relabeled. A
busy deployment must finish or reconcile that work before retrying.

Existing Terraform applies configure the protected worker, retire legacy IAM
authority and align gateway/tick settings while admissions stay paused. The
script checks the customer-source boundary, remaining managed attachments,
worker image/service account, and gateway/tick release agreement before applying
admission. It then waits for KEDA readiness and restores the original schedule
setting. A failure after pause attempts to keep admission and scheduling stopped;
recovery failures are reported. It does not grant cluster access, delete unknown
Kubernetes grants, restore legacy administrator authority or unpause workers that
were already operator-paused.

The input is an **operator-reviewed live qualification record**, not automated
canary evidence. Do not generate it from unit tests or Terraform booleans. Keep
it and the referenced report private. Its JSON fields are:

| Field | Required value |
| --- | --- |
| `schema` | `1` |
| `account`, `region`, `environment` | Exact deployment target |
| `source_sha` | Full source commit of the selected release |
| `gateway_image`, `worker_image` | Target-account `adp-gateway` and `adp-agent-runtime` image URIs pinned with `@sha256:` |
| `reviewed_by` | Attributed reviewer of the live report |
| `clusters` | All EKS cluster ARNs in every enabled region of the account |
| `report` | Object with `file` (adjacent report filename) and its `sha256` |
| `checks` | Object containing each check below with value `"passed"` |

Required checks are `coding`, `github_renewal_over_one_hour`, `cancellation`,
`tool_tokens`, `logs`, `marker_and_door`, `vault_raw_proxy_file`,
`customer_role_refresh_chaining`, `victim_substitution_denied`, and
`all_cluster_source_isolation`. The report must identify actual fixture owners,
run IDs, timestamps, images, observed identities, credential lifetime and
revocation results, and the all-cluster inventory including historical implicit
creator access. The helper rechecks the current cluster inventory, EKS entries
and aws-auth role/account mappings; those API checks alone cannot prove historical
implicit-creator isolation. Existing source-role grants stop the migration for
review in their owning configuration.

The original pause state and stage are stored privately in
`worker-migration.json` inside the existing upgrade run directory. To retry an
interrupted run, use the retained checkout's `deploy.sh --update --resume` with
the same target and `--migrate-workers` evidence. The script rechecks live state
on resume. Retain this directory; do not start a fresh run to lose the original
operator pause state. Admission and security inputs are retained in Terraform's
release configuration for subsequent source and published-release upgrades.

### Legacy qualification-file support for prepared installations

Normal installations and recovery use automatic worker startup described above.
The explicit maintainer migration command also retains compatibility with a
reviewed qualification file for an older prepared installation. That advanced
path accepts an `initial_admission` object after the same deep qualification:

| Field | Required value |
| --- | --- |
| `mode` | `admit-prepared-workers` |
| `state_lineage` | Exact original webhook Terraform state lineage |
| `state_serial` | Integer serial of that same original state snapshot |
| `scaledjob_uid` | Observed UID of `adp-agents/agent-scaledjob` |

This records reviewed admission intent; it supplies no qualification results.
The same `--update --migrate-workers` command verifies the original state and
live paused worker before beginning. Its rollout must be prepared, inactive and
paused, using the original legacy service account and role. The canonical
cutover still requires all compatibility, image, credential-renewal, drain,
source-isolation and runtime checks before removing this one initial pause.
No readiness or deployment permission follows from merely adding the object.

An ordinary operator pause remains closed when this object is absent. The
helper rejects an already protected or unpaused original snapshot, a replaced
ScaledJob, or additional pause controls. Initial admission intent cannot be
added or changed while resuming an existing migration; retain its reviewed
record and original state snapshot through the full run.

Native Terraform tests cover preparation, region/environment scoping, incomplete
activation, mutable-image refusal, protected identity selection and legacy IAM
retirement. Provider-free expression tests cover dev/staging/prod tick wiring and
EKS principal exclusion. Shell tests cover environment overlays, backend isolation
and gateway rollout refusal using command doubles. Live acceptance is separate.
