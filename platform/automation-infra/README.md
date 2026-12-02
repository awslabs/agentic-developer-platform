> **Runner routing — 26 September 2026:** Per owner instruction, every project
> GitHub Actions job now selects the existing `arc-runner-org` pool literally,
> including deployment/build jobs and agent workflows. `ARC_RUNNER_LABEL` does
> not override workflow placement. Dedicated runner-group installation steps
> below describe the earlier isolation design and are not prerequisites for
> scheduling these workflows. Protected environments, source verification,
> OIDC exchanges, and identity checks still apply. Selecting a runner does not
> grant its jobs deployment or agent permissions.

# Trusted automation cutover (#5674)

This state separates reviewed infrastructure and publishing workflows from
repository jobs. It is a code/configuration change until an operator performs
the rollout. Do not run an apply, change a live role, rotate secrets, or change
engine transport as part of a PR review.

## Permission inventory

| Caller | Required operations | Deliberately excluded |
|---|---|---|
| Ordinary repository runner | Existing model/gateway transport; ECR pull; own logs; upload PR source and start/poll the existing gateway build project with its exact nonpublishing PR role | Lambda mutation/invocation, publishing builds, ECR push, tenant objects/state, IAM mutation, role assumption, EKS administration, KMS policies/grants, SSM |
| Gateway PR smoke build | Read its own source archive; write its own build logs; local Docker build/run | ECR publication, secrets, Terraform state, other project archives, deployment |
| Publishing build dispatcher | Start/poll the exact `build_project_names`; upload their source archives; inspect published image digests | Project mutation, changing service roles, IAM, Kubernetes deployment, secrets |
| On-demand scan dispatcher | Existing Security Agent space and exact service role; nonpublishing Grype/Syft projects; scan source/evidence prefixes | Deployment, tenant/state reads, secrets, publishing builds |
| Public-rule ingestion | Read benign canaries and publish only public YARA rule versions under a separate protected rules identity, away from deployment nodes | Other bucket objects, builds, deployment, tenant data and secrets |
| Each CodeBuild project | Its own source prefix, log group and declared output repositories/artifacts | Sibling projects, identity mutation, service control, secrets/state; its service trust pins the exact project ARN |
| Trusted deployment | Infrastructure APIs, exact admitted workload roles and executable targets, immutable operator-owned ceilings, explicit deployment secret reads, admitted EKS clusters | Unbounded roles, mutation of automation identities/ceilings/operator state, tenant vaults, role chaining |
| Gateway smoke/live checks | Exact smoke-token ARN and three environment-specific gateway configuration parameters | Deployment, arbitrary secrets and parameters |

`deployment-workflows.json` and `build-workflows.json` enumerate the workflows
admitted to the trusted group. The ordinary runner's action and resource ceilings
are shared by active and legacy Terraform. Explicit `NotAction`/`NotResource`
denies prevent an attached or resource policy from restoring service escalation.
All GitHub Actions jobs run on ARC. Container smoke checks reuse the existing
`adp-<environment>-gateway-build` CodeBuild project and smoke buildspec. No extra
CodeBuild project is created. Release builds retain the project's publishing role
and existing source path. PR runs explicitly select
`adp-<environment>-codebuild-gateway-pr`, which can read only
`codebuild/src/adp-<environment>-gateway-build-pr/*` and write build logs.
This prefix is separate from the release source prefix; PR callers cannot replace
release archives, and the PR role explicitly denies publication and other APIs.
The runner grants `iam:PassRole` only for that exact role to CodeBuild. Its
boundary also denies `StartBuild` when the `codebuild:serviceRole` condition is
missing or names another identity. Removing the workflow override therefore
cannot inherit publishing credentials. AWS documents these controls in the
[CodeBuild action and condition reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_codebuild.html).
Infrastructure PR workflows validate with the backend disabled. Their real plans
remain available by manual dispatch from main under the protected deployment
environment. One-shot maintenance, diagnostics, ingestion and teardown workflows
use that same reviewed identity; none rely on the repository runner boundary.

Deployment/build jobs verify their source is an ancestor of the reviewed main
workflow commit before obtaining credentials. Scan jobs intentionally inspect
arbitrary accepted source revisions, so their credential action is loaded from
protected main independently of the source checkout; they receive only the scan
identity and do not use deployment nodes.

Existing GitHub engine transport is a separate rollout. Preserve its *existing*
secret inputs by putting their complete ARNs in `runner_transport_secret_arns`
(active factory) / `transport_secret_arns` (legacy). The runtime module accepts
only exact GitHub runner/app inputs, including the six-character secret suffix;
it rejects wildcard prefixes, tenant vaults and deployment credentials. This does
not rotate keys or switch the engine transport. Do not omit required existing
transport inputs during cutover.

## Scope a build dispatcher to one component

Existing installations retain their current ECR read scope and Cyber worker
image-tag publication when the new inputs are omitted. For an executor-only
installation, supply both restrictions alongside the exact project inventory:

```hcl
build_project_names             = ["adp-dev-superplane-executor"]
build_ecr_repository_names      = ["adp-superplane-executor"]
build_publish_worker_image_tag = false
```

`build_ecr_repository_names` accepts exact repository names, not ARNs or
wildcards. Its default `null` retains the previous `adp-*` read scope for existing
multi-image consumers. `build_publish_worker_image_tag` defaults to `true` for
existing Cyber worker publication; set it to `false` to remove the entire SSM
write statement. Project dispatch and source staging remain limited to
`build_project_names`. These inputs do not create a CodeBuild project or ECR
repository; verify those separately in their canonical owning states.

## Superplane source and paid release capabilities

The independent **automation state owner** can enable these default-off build
capabilities for the protected `aws-e/adp` workflows:

```hcl
enable_superplane_operator_source = true
enable_superplane_paid_release    = true
```

Source export adds only versioned read/write of
`superplane/releases/operator-source/<environment>/*/{bundles,consumers,manifests}/*`
and metadata reads of the one `adp-terraform-state-<account>` bucket. Paid release
adds only `adp-<environment>-superplane-paid-worker` to project/source dispatch,
`adp-superplane-paid-worker` to an explicit ECR read inventory, conditional writes
to `superplane/releases/paid-worker/dispatch/*/{claim,child}.json`, and bucket
versioning/lifecycle reads. The lifecycle IAM action is
`s3:GetLifecycleConfiguration`. Existing null ECR inventory retains its previous
read scope. Source-only and paid-only flags work independently. No delete, claim
reset, bucket changes, IAM mutation, runtime deployment, or source-repository
token delegation is granted. Human recovery reads remain with the existing
operator; the paid CLI itself only writes its durable evidence.

Use the existing reviewed inputs and backend of this maintained root, never the
domain installation state or its connected role. For the current dev rollout the
state owner must independently verify account `879318057152`, region `us-east-1`,
state key `dev/trusted-automation/terraform.tfstate`, existing role
`adp-dev-trusted-build`, and source destination authorization. Keep all current
inventory inputs; do not replace them with a demo-only subset. With that owner's
already authorized profile active, the handoff commands from the repository root
are:

```bash
aws sts get-caller-identity
terraform -chdir=platform/automation-infra init -reconfigure \
  -backend-config=bucket=adp-terraform-state-879318057152 \
  -backend-config=key=dev/trusted-automation/terraform.tfstate \
  -backend-config=region=us-east-1 \
  -backend-config=dynamodb_table=adp-terraform-locks \
  -backend-config=encrypt=true
terraform -chdir=platform/automation-infra plan \
  -var-file=/private/existing-reviewed-automation.tfvars \
  -var=enable_superplane_operator_source=true \
  -var=enable_superplane_paid_release=true \
  -target=aws_iam_role_policy.build_dispatch \
  -out=/private/superplane-build-authority.tfplan
terraform -chdir=platform/automation-infra show -no-color \
  /private/superplane-build-authority.tfplan
```

Keep the existing lock table configured before creating the saved plan. Terraform
stores the backend configuration in saved plans; `apply -lock=true` cannot provide
remote locking when that backend has no locking mechanism configured. A plan
created without the lock table must be superseded by a newly reviewed plan after
correct initialization. Do not disable locking or discard a checksum mismatch to
get past initialization; reconcile the existing backend with its state owner.

Review must show **one in-place update**, solely
`aws_iam_role_policy.build_dispatch`, retaining all existing project/role/trust
identities and adding only the bounded statements above. Refuse create, delete,
replacement, unrelated drift or any role/trust change; targeting can include
dependencies, so it is not itself proof of scope. After review and authorization,
apply that exact saved plan:

```bash
terraform -chdir=platform/automation-infra apply \
  /private/superplane-build-authority.tfplan
```

Retain both opt-ins in the owner's normal inputs to avoid reverting them later.
The domain build preparation must separately create the dedicated paid project
and immutable repository before dispatch. Both workflows are main-only, manual,
and use the existing protected `adp-build-dev` environment. The source workflow
publishes private repository history only to the explicitly authorized operator
and destination; successful source receipts, not unauthenticated manifest fields,
provide the independent manifest hash/version trust anchor. See
[operator source transport](../../modules/domain-apps/superplane/releases/OPERATOR-SOURCE.md).

## Ordered rollout

This is an upgrade procedure after GitHub has already been connected. It does
not add upfront GitHub setup to the canonical fresh-deployment guide.

1. Using the operator's existing deployment profile, verify the AWS account and
   obtain the rollout authorization required by the canonical deployment guide.
   Inventory the existing engine transport's exact secret ARNs and all custom
   repository IAM/RBAC bindings. Retain the operator identity throughout.
2. Bootstrap this **independent Terraform state** with the operator identity.
   Supply `name_prefix`, `environment`, `aws_region`, `cluster_name`, `repository`,
   exact `deployment_secret_arns`, optional existing `security_agent_space_id`,
   exact `deployment_db_user_arns` for retained database diagnostics/evaluations,
   `additional_cluster_names` for the Cyber/domain clusters, `cape_instance_ids` for
   the existing image-registration host, and `build_project_names` from the reviewed
   platform/agent-context outputs. Use the protected backend key
   `<environment>/trusted-automation/terraform.tfstate` (the deployment identity explicitly denies this prefix). The GitHub OIDC provider must already
   exist; this state does not silently replace or broaden it.
3. Create GitHub environments `adp-deploy-<environment>` and
   `adp-build-<environment>` and `adp-scan-<environment>` and `adp-rules-<environment>`. Require an independent reviewer, prevent self-review,
   disable admin bypass, and allow **only the main branch**, including rejecting
   tags. Set `ADP_DEPLOY_ROLE_ARN`, `ADP_BUILD_ROLE_ARN`, `ADP_SCAN_ROLE_ARN` or `ADP_RULES_ROLE_ARN` from this state's outputs,
   and `ADP_DEPLOY_REGION`, in their respective protected environments. Set `ADP_DB_USER` to the reviewed
   database username for diagnostic workflows; no master secret is fetched.
4. Configure the `adp-deployment` runner group for only the deployment repository
   and the exact `repository/.github/workflows/<name>@refs/heads/main` entries from
   both workflow inventories. Enable `restricted_to_workflows`. A runner label
   alone is not access control. Install `runner-isolation.yaml` and the ARC scale
   set with `runner-values.yaml`, replacing the org and **reviewed runner image
   digest**. Build `platform/automation-infra/Dockerfile` from a reviewed ARC image digest
   to add the PostgreSQL client and PyYAML. Use the `platform/arc-runner/Dockerfile` tool inventory (AWS CLI,
   Terraform, kubectl, Helm, Python, Node and archive tools), pinned by digest.
   Workflow checks fail if a required tool is absent; jobs cannot use sudo. Keep its GitHub App installation secret in
   `arc-deployment`; never mount it in the job pod. The pod has no IRSA, Pod
   Identity association, Kubernetes token or service-account deploy binding.
   Its separate tainted node pool prevents kernel sharing with repository jobs.
5. Prove each protected identity can be obtained on the trusted runner. With an
   operator GitHub token able to read environment/group settings, run
   `verify-cutover.py --account <id> --repository <owner/repo> --environment <env>
   --group-id <id> --purpose deployment`, and repeat with `--purpose build`.
   Repeat with `--purpose rules` for the public-rule publishing identity.
   Repeat with `--purpose scan` for the scan identity (no deployment runner group
   is used by scanning). The deployment role supports a three-hour session for the existing two-hour
   Windows image build and its teardown. Other deployment jobs request one hour.
   The scan role supports the existing six-hour job
   ceiling; its service role remains separately scoped and service-only.
   This checker reads configuration; it does not grant missing access. Save
   successful identity checks and reviewed Terraform plans as rollout evidence.
6. Apply per-project build roles/source-prefix changes, including the restricted
   gateway PR role, with the trusted deployment/operator identity. Reuse the
   existing gateway build project; do not create a second project. Exercise a publishing
   build and a gateway PR smoke build. Then update active/legacy runner policies
   and remove their EKS edit policies and service-account RBAC bindings **together**.
   Include webhook `scaledjob-rbac.tf` in this cutover. Set the retired
   `manage_ci_runner_cluster_admin` input to false; true is now rejected.
   Platform state excludes the trusted deployment access entry because this
   independent state owns it, avoiding duplicate-entry conflicts. Confirm custom/onboarded
   repository roles use the narrowed boundary and have no independent Kubernetes
   deploy binding. A stale binding can bypass the AWS restrictions. Remove ordinary runner ARNs
   from `cyber_cluster_admin_principal_arns` and other domain admin inventories.
   Do not add the independently managed trusted role to those inventories.
7. Run an ordinary repository job using the unchanged engine transport; verify
   approved inference/GitHub operations succeed, and Lambda mutation, a publishing
   `StartBuild`, tenant-object reads and Kubernetes deployment are denied. Verify
   gateway `StartBuild` fails with the role override omitted or changed to the
   publishing role, and succeeds with the exact PR role. Confirm PR source cannot
   overwrite a release archive and the PR role cannot publish to ECR.
   Verify
   a second tenant's secret is denied, including when another policy allows it.
   Confirm the trusted identities can still plan/apply after the boundary update.

Do not apply the new runner boundary first. Do not restore broad runner grants
to repair a failed deployment; use the retained operator/trusted identity. Stop
cutover if any existing operational workflow has not been moved to an appropriate
reviewed identity. Security scans remain on demand and need their existing scoped
scan identity preserved; never give scanning jobs the deployment identity.

## Frontend publishing while the full cutover is pending

`gateway-frontend-deploy.yml` publishes frontend-only changes through a separate
OIDC role. `frontend-publishing.tf` grants access only to the existing gateway
frontend bucket, its CloudFront distribution, and the exact SSM parameters used
by the build. It does not grant IAM, EKS, CodeBuild, or backend deployment access.
The regular Gateway Deploy workflow still owns backend and manual full releases.

The operator provisions this role in the independent automation state after
reviewing the plan, using the existing state inputs and targeting only
`aws_iam_role.frontend_deployment` and
`aws_iam_role_policy.frontend_deployment` while the broader cutover remains
incomplete. Create `adp-frontend-deploy-<environment>` with an exact main-only
branch policy and admin bypass disabled. This private repository's current GitHub
plan does not support required environment reviewers, so do not use this
frontend-only environment for the broader trusted deployment role. Set its
`ADP_FRONTEND_DEPLOY_ROLE_ARN` from Terraform's
`frontend_deployment_role_arn` output and `ADP_DEPLOY_REGION` to the deployed
region. Verify by dispatching Gateway Frontend Deploy from `main` and checking
the published HTML and completed CloudFront invalidation. Do not put this role
in the build environment or use it for Gateway Deploy's backend job.

## Gateway backend release profile

`gateway-backend-deployment.tf` is an opt-in identity for the existing gateway
release, migrations, and pricing finalization workflows. It does not grant IAM
mutation, Terraform access, tenant-secret reads, or cluster-wide Kubernetes
access. Its EKS policy is limited to the `adp-gateway` namespace, and its
CodeBuild dispatch targets the existing gateway project whose service role must
already have the per-project boundary. The three stable gateway secrets must
exist before a release; the workflow no longer creates or rotates them.

Use the operator identity and the independent automation state to plan and
apply with `-var enable_gateway_backend_deployment=true` in addition to the
state's normal account inputs. Retain this opt-in on every later plan; the role
has `prevent_destroy` so an omitted opt-in fails rather than deleting the live
release identity. Inspect the plan for the exact role, inline policy, boundary,
and namespaced EKS access entry. Do not target or enable the broader
`aws_iam_role.deployment` to recover gateway releases.

Create `adp-gateway-deploy-<environment>` with an exact `main` branch policy and
admin bypass disabled. Set its `ADP_DEPLOY_ROLE_ARN` to the
`gateway_backend_deployment_role_arn` output and `ADP_DEPLOY_REGION` to the
deployed region. Gateway Deploy's frontend job uses the existing
`adp-frontend-deploy-<environment>` identity. The self-hosted
`arc-runner-org` pool supplies execution only; both roles use explicit GitHub
OIDC and have no ambient runner credential fallback. Run the Gateway Deploy
workflow from `main`, then verify its build, gateway rollout, migrations,
pricing, and smoke jobs before calling the release complete.

## Smart Endpoint deployment profile

`smart-endpoint-deployment.tf` supplies the separate opt-in identity selected by
the push-only Smart Endpoint workflow. It does not widen the gateway publisher.
The profile permits the endpoint's Terraform state and lock, two image
repositories, one CodeBuild project, and two workload roles. Role creation
requires operator-owned permissions boundaries: the reconciler can only connect
as the configured database user, and the builder can only read its source,
publish the two images, and write its build logs. The publisher cannot edit or
remove those boundaries or change EKS access entries.

Before enabling automatic publication, the platform/infra owner must bootstrap
this profile through the existing independent automation state, retaining its
normal inputs and adding `enable_smart_endpoint_deployment=true` and
`smart_endpoint_rds_username` from private gateway configuration. Retain these
inputs on subsequent plans. With the existing authorized operator identity,
install `smart-endpoint-release-rbac.yaml` before granting the EKS release group
access. This requires Kubernetes ValidatingAdmissionPolicy v1 support. The file
creates the endpoint namespace and installs name-scoped update permissions;
admission rules restrict creation (which Kubernetes RBAC cannot name-scope),
keep the pool at one g5.xlarge, and prevent workload access to other service
accounts, mounted secrets or host privileges. Do not replace this with
cluster-admin access. No operator bootstrap is performed by the release job.
The same bootstrap file installs a separate fail-closed worker policy, matched
to `system:serviceaccount:adp-gateway:smart-endpoint-reconciler`, before the
release group can grant Deployment patch access. It permits only changes to
the claim annotation: Deployment configuration, labels, other annotations,
owner references and finalizers must stay unchanged. Kubernetes-managed
bookkeeping can still change as the API processes the annotation update.
The policy does not match `deployments/scale`, preserving enable/disable access.
For an existing installation, install this policy and its Deny binding before
running the repaired worker; the worker and publisher cannot edit either guard.

Create `adp-smart-endpoint-deploy-<environment>` with an exact `main` branch
policy and admin bypass disabled. Set its `ADP_DEPLOY_ROLE_ARN` to
`smart_endpoint_deployment_role_arn` and `ADP_DEPLOY_REGION` to the deployed
region. The current workflow selects the `dev` environment. The release cannot
run until these operator-owned prerequisites exist; local policy tests do not
establish that they have been installed.

The von publisher initializes replicas to zero only on creation, then sends
configuration patches without replicas. It deliberately does not use
`kubectl apply` for von, including on legacy objects with a last-applied
annotation: image updates never take replica ownership from the reconciler.
Enabled image rollouts replace the existing pod without a surge, so they do not
wait for a second GPU that the pool forbids; this entails a serving interruption.
Each operation claim writes a unique annotation using Kubernetes resource-version
checks before scaling with that returned version. Therefore a replacement claim
invalidates delayed writes even if its replica target is unchanged. The worker
needs named deployment `patch` as well as scale access for this fence. Renewal
loss cancels the action; finite HTTP timeouts and an overall deadline bound
calls, while version checks protect against synchronous requests that finish
after cancellation.

## Local validation

`terraform test` in `modules/agent-factory/infra/modules/runner-iam` and
`platform/infra/modules/codebuild` renders policies with mocked AWS providers.
`terraform validate` in this directory checks the standalone bootstrap state.
Workflow/cutover tests exercise the GitHub trust requirements without contacting
GitHub or AWS. These are code-level checks, not evidence that a live installation
has completed the migration.

## Workload admission and operational identity repairs

The deployment role no longer gets a prefix-wide role factory. Supply
`deployment_role_boundaries` (exact role ARN to exact ceiling ARN),
`deployment_managed_policy_arns`, `deployment_instance_profile_arns`, and
`deployment_execution_resources` (exact
Lambda, CodeBuild, and EC2 targets). Role creation, inline-policy writes,
managed-policy attachment, trust changes and boundary assignment require the
registered ceiling. Boundary removal is denied. Boundary policies and automation
identities/policies are immutable to deployment; their metadata stays readable
for Terraform refresh. `PassRole` is confined to the admitted role list and AWS
services; it deliberately does **not** use `iam:PermissionsBoundary`, which AWS
does not provide for that action. Existing executable mutation is also scoped,
because updating Lambda code can inherit a role without a new PassRole check.

Admission runs automatically in this independent state's plan, under the
operator identity. `verify-workload-inventory.py` checks actual role boundaries,
rejects IAM mutation, role chaining, open-ended workload API ceilings and
unbounded executable capabilities. It verifies each executable's current service
role, every local role trusting the cluster's IRSA provider, managed/self-managed node roles, Fargate roles
and Pod Identity associations. The empty inventory denies all deployment AWS actions and grants no Kubernetes access;
an IAM API deny alone would not prevent kubectl authentication. Unknown node identities or cross-account workload targets fail admission.
`iam-write-actions.json` is the write-action inventory from AWS's IAM service
reference (retrieved 2026-09-23); review it when changing supported IAM APIs.

Prepare approved workload ceilings with the operator, then attach them using
`automation_permissions_boundary_arn` in the platform, gateway, agent-factory,
legacy runner and cyber Terraform roots. The input reaches their local role
modules; existing specialized runner/build boundaries stay in place. Null is
only for operator bootstrap. Keep the approved value in each root's deployment
configuration so Terraform never attempts to remove it. New roles are admitted
by the operator after bootstrap; subsequent automation can reconcile or recreate
them only with the same required ceiling. Up to eight grouped lifecycle policies
are available under IAM's attachment quota. Plans fail if the reviewed inventory
exceeds that quota. Complete admission **before** enabling the protected GitHub
environments or removing the old runner's permissions.

Configure `runner_gateway_execution_arns` in the active root (or
`gateway_execution_arns` in the legacy root) with the reviewed API ID, stage,
HTTP method and required `/agent/` or `/internal/` route. An example is
`arn:aws:execute-api:us-east-1:123456789012:abc123def4/dev/POST/internal/bedrock/invoke`.
Explicit `[]` disables gateway invocation; no API, stage or method wildcard is accepted. In a fresh active-factory installation, null derives the API and stage from the already-deployed environment's operator-owned SSM endpoint and enumerates POST agent/internal and GET internal methods, preserving the canonical gateway-before-factory deployment order.
The environment now determines shared CodeBuild/SSM resource names independently
of the runner role's `-agent` suffix. For scan triage's optional gateway mode,
supply `scan_gateway_execution_arns`; direct Bedrock inference remains available.
All four nightly ledger jobs use the existing scan identity. Ordinary runners
have no ledger object/list grants.

Create `adp-checks-<environment>` with the same main-only independent review
protection. Set `ADP_CHECKS_ROLE_ARN` from `checks_role_arn`, and set
`ADP_SMOKE_REFRESH_TOKEN_ARN` to the exact value of `smoke_refresh_token_arn`.
The reusable smoke call explicitly forwards `id-token: write`. The scheduled
live check gets its own credentials as well. If no smoke token is configured,
smoke reports that it is skipped; IAM errors with a configured token still fail.
Cognito `InitiateAuth` is authenticated by that refresh token, not an IAM grant.
Stage 1 Terraform/Kubernetes diagnostics remain a separate protected deployment
job. The existing E2E role is obtained before its first configuration read.

GitHub issue agent workflows now select their existing repository-scoped GitHub
task tracking (`BEADS_ENABLED=false`) and do not initialize/sync the shared
cross-account Beads database. This changes workflow authority, not stored data.
Export any Beads-only tasks into the repository's GitHub tracker as a separately
reviewed data migration before relying on them in those workflows. Local Beads
and explicitly configured standalone integrations remain available. Repository
agents also no longer automatically acquire platform Kubernetes or SkyPilot
credentials; infrastructure work uses the protected deployment workflows or the
existing separately bound customer-task credential path.

Cyber workflow wrappers retain app-owned composite implementations. Worker
manifest extraction executes inside its existing CodeBuild job with Docker
networking disabled, and only that project's declared artifact prefix is
writable. The publishing dispatcher updates only the exact worker build-tag
parameter; no Docker daemon is mounted into the protected ARC runner.

L5 Transform image publication alone uses an isolated `ubuntu-24.04` hosted
runner because ARC has no Docker daemon. The job still requires protected main,
the selected deployment environment, OIDC authority and reviewed source checks.
All other L5 publication, installation, diagnostics and qualification jobs stay
on ARC. A hosted assignment failure reports the exact run/attempt and requires
repairing the reported runner availability; it never attaches Docker to ARC or
falls back to forwarding cloud credentials to a remote builder.

The GitLab required PR check executes the real handler/helper unit contracts
without live credentials. Deployed webhook-contract and fleet checks run on
protected main with the checks identity. Configure their exact
`gitlab_checks_secret_arns` and `gitlab_checks_queue_arn`; SSM reads enumerate
only the existing GitLab/webhook test configuration keys. The browser image
build now uses the same protected publishing lane and Terraform-owned project
contract as the worker image build.

The admission checker accepts only the finite API catalog in
`workload-actions.json`. An unconditional `Deny`/`NotAction` must close all other
APIs, including future service operations. Execution is currently verified only
for Lambda, CodeBuild and EC2/SSM targets; other execution services require an
explicit extension and tests before admission. Customer credential brokers that
legitimately chain roles are not compatible with this deployment ceiling and
must remain operator-managed until a separately reviewed broker ceiling exists.
Do not enable deployment access for a cluster containing such an unadmitted role.
The operator must also review data paths: mutable image repositories, source
archives, event inputs and secrets must not feed an unadmitted privileged service.
API admission is not a proof of arbitrary application dataflow safety.

Mutable managed policies are checked for every existing role/user/group and
boundary attachment. Policies attached outside the admitted bounded roles, or
used as any identity's boundary, are rejected. New mutable policies may be
created only at their exact admitted ARNs and attached only to admitted roles.
Re-run admission after operator changes to these attachments.

### Gateway deployment on the existing ARC pool

Gateway deploy, migrations, smoke-test deployment helpers, pricing finalization,
and gateway infra apply select `arc-runner-org` in the `Default` group. This
uses the existing runner with its reduced ambient role. Use the ARC scale-set
label directly (`runs-on: arc-runner-org`), matching working CI jobs; an explicit
`group: Default` selector left release jobs queued even while this pool was idle. These jobs retain their
protected environments, reviewed main-source checks, and explicit trusted OIDC
credential exchange with no ambient credential fallback. No runner IAM policy is
expanded by this routing change. This pool does not provide the dedicated node
and tokenless service-account isolation described for `arc-runner-deployment`.
Other deployment workflows retain their dedicated runner selection.

## CI identity repair (27 September 2026)

The live build dispatcher was configured for the executor only, while the main
workflows also dispatch Superplane API/controller/monitor, agent-context images,
and the agent runtime. `environments/dev/automation-ci.tfvars.json` records the
reviewed existing projects and ECR repositories for those lanes. Supply this as
an override **after** the retained operator inputs; it is not a complete input
file for an unrestricted apply. Recovery targets are `aws_iam_role_policy.build_dispatch`
and `aws_iam_role_policy.browser_checks`. Keep unrelated deployment inputs and
resources intact. Verify existing project/repository names before adapting it to
another installation.

Browser suites use the separate `adp-browser-checks-dev` GitHub environment,
restricted to main, with `ADP_CHECKS_ROLE_ARN` pointing to
`adp-dev-browser-trusted-checks`. Enable `enable_browser_checks` to provision that
identity. It reads the exact test-admin secret, authenticates against the existing
Cognito pool, reads five dashboard parameters and filters two fixture log groups.
The lightweight smoke-check role retains its existing permissions. Neither
browser checks nor build dispatch receives deployment or IAM mutation authority.

The consolidated Product regression runs from the existing protected gateway
deployment environment. Set `enable_product_regression_checks=true` alongside
`enable_browser_checks=true` and put the same browser role ARN in that environment's
`ADP_CHECKS_ROLE_ARN`. This explicitly adds only the repository's
`adp-gateway-deploy-<environment>` subject to browser-role trust and permits a
three-hour checks session for the two regression passes. Existing browser jobs
continue requesting one hour. The Product workflows install Chromium, verify the
named release's signed observations and maintained fixture pairing, use the
checks role for live scenarios, and return to the deployment role to publish
signed evidence. They share the existing live-evaluation concurrency group.
This setup supplies no missing scenario adapter and does not create acceptance
evidence until the live assertions and cleanup actually pass.

Runtime image publication waits for the model-readiness job in
`adp-model-checks-dev`. Its `ADP_CHECKS_ROLE_ARN` names
`adp-dev-model-trusted-checks`; the role can inspect availability and invoke only
the explicitly inventoried runtime defaults. The check retains a bounded live
invocation but does not register use cases or accept Marketplace agreements.
Account model-access preparation remains a platform deployment operation.

Chat releases use `adp-chat-deploy-dev`, with `ADP_DEPLOY_ROLE_ARN` naming
`adp-dev-chat-trusted-deployment`. `enable_chat_deployment` provisions the exact
chat CodeBuild/source scope, read-only agent-factory state and gateway URL access,
model verification, and EKS admin access scoped to `adp-gateway-agents`. It does
not grant IAM, Terraform state writes, other namespaces, or model registration.
CI uses the existing namespace and verifies model access; standalone setup keeps
its original namespace creation and model preparation behavior. Provision the
namespace with the owning factory deployment before enabling this lane.

Agent Context releases use `adp-context-deploy-dev` and its
`adp-dev-context-trusted-deployment` role (`ADP_DEPLOY_ROLE_ARN`). Enable
`enable_context_deployment` for exact configuration/ECR reads, the existing
callback key, and Kubernetes access confined to `agent-context`. Release jobs
verify the existing bound `platform-data` and `zoekt-index` claims; platform
setup owns the namespace, CSI driver, StorageClass and PersistentVolume. This
identity does not create IAM resources or mutate cluster-scoped storage.

## SkyPilot manifest deployment

`enable_skypilot_deployment=true` provisions the dedicated
`adp-<environment>-skypilot-trusted-deployment` identity for
`superplane-k8s-deploy.yml`. Its protected environment is
`adp-skypilot-deploy-<environment>` and must permit only main. Set
`ADP_DEPLOY_ROLE_ARN` to that role and `ADP_DEPLOY_REGION` to the cluster region.
The identity reads the nine existing Superplane configuration parameters and
manages namespaced objects only in `skypilot`; it has no secret-value reads,
Terraform, IAM mutation, publishing, or Superplane control-plane authority.
The workflow prepares its pinned YAML parser in an ephemeral Python environment.
Validate with `dry_run=true` before an intended manifest rollout.

## Automatic worker image rollout

`Agent Worker Image Build` runs the adapter, installation-boundary and Task API
checks before building. Its deployment job then resolves the full source SHA to
an ECR digest, adds that digest to gateway trust, rolls and verifies every gateway
pod, and updates the worker ScaledJob with KEDA's `gradual` strategy. Running jobs
keep their images and trusted digests. Optional prepull, warm-pool and model-probe
CronJob workloads also receive the image. The probe retains its schedule,
suspension and limits; existing Jobs are unchanged. The job does not apply webhook Terraform or enable any
agent authority flags. Domain-owned worker images retain their own release path.

Bootstrap `enable_worker_deployment=true` in this module using the operator's
retained inputs. Install `worker-release-rbac.yaml` in the existing cluster. Set
up GitHub environment `adp-worker-deploy-<environment>` restricted to `main`, with
`ADP_DEPLOY_ROLE_ARN` from `worker_deployment_role_arn` and `ADP_DEPLOY_REGION`.
The role can read the worker ECR digest and update only the two worker release
SSM parameters, read parameter metadata, and use the webhook DynamoDB KMS key
only through SSM for the trusted-image parameter. Rollout preserves that
parameter's existing encryption key. Kubernetes RBAC names the worker templates and gateway config;
it grants neither cluster administration nor IAM mutation. Bootstrap this once
per deployment target before enabling automatic releases.

Keep this RBAC manifest current when upgrading the rollout script. Writer
promotion needs `get`/`patch` on only the existing
`adp-agents/persona-model-invocability-probe` CronJob; it cannot create Jobs or
read or change other CronJobs. Install the updated named Role before retrying
a release that reports this CronJob permission missing. Writer
discovery requires namespace-wide `get`/`list` for Deployments, ReplicaSets and
Pods in `adp-gateway`, so an unregistered process cannot escape inspection.
Deployment `patch` remains restricted to `bedrockgateway` and the optional
`chat-sandbox-gateway`. Existing Pod exec permissions are unchanged; no Secret,
ServiceAccount, Role or cluster-wide permission is added.

For each additional writer in the protected `ADP_GATEWAY_WRITER_INVENTORY`, an
operator must install an explicit supplemental grant in the same namespace.
Review the inventory's Deployment name and live UID first; replace the example
name below with only the enrolled Deployment names. Kubernetes RBAC binds names;
the rollout separately enforces the inventory's UID, container and entrypoint
before changing trust. Do not grant wildcard Deployment mutation or grant the
release identity permission to install its own RBAC. Save the target-specific
manifest privately, review its server dry run and diff, and apply it using the
operator's existing authorized identity:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: adp-worker-release-enrolled-writers
  namespace: adp-gateway
rules:
  - apiGroups: [apps]
    resources: [deployments]
    resourceNames: [operator-gateway]
    verbs: [patch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: adp-worker-release-enrolled-writers
  namespace: adp-gateway
subjects:
  - kind: Group
    name: adp:worker-release
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: adp-worker-release-enrolled-writers
```

Before retrying, verify the release identity can read the namespace inventory,
patch each exact enrolled writer and access only the existing authority
ConfigMap. Verify unrelated Deployment patches and Secret reads remain denied.
For exec, use `kubectl -n adp-gateway auth can-i create pods --subresource=exec`
and the corresponding `get` check. `pods/exec` in this CLI is a Pod name, not
the exec subresource; do not add Pod creation rights to satisfy that check.
A denied check reports the missing verb, resource and namespace. Authentication
or API connection failures are reported separately and must be resolved before
changing RBAC. Save the prior Roles and bindings privately so an operator can
restore their rules if needed; rolling back RBAC does not roll back image trust.

Successful rollout records the source SHA and digest in
`/adp/<environment>/webhook-ingress/deployed-worker-image`. Webhook CI reads that
pin and the current trust list as its final Terraform overlay, preserving them
through later infrastructure updates. Explicit authority rollout inputs still
have precedence. Full platform release deployments select their own release
images; this pin is for the continuous worker/webhook CI path. A late build of
an older ancestor is skipped. Worker, gateway and webhook CI deployments share
a concurrency group; running deployment jobs are not cancelled.

To retry a failed rollout, rerun the failed workflow job. Trust additions are
idempotent. If gateway verification fails, workers retain their previous image.
Manual rollback must select a reviewed source revision and update the persisted
pin as well as the templates; changing a mutable `latest` tag does not roll out.

### Superplane automation source ownership

Superplane's build publication contract and dedicated SkyPilot deployment
resources are defined in
[`modules/domain-apps/superplane/infra/automation`](../../modules/domain-apps/superplane/infra/automation/README.md).
This root remains their composition/state owner and owns the shared build role.
Existing inputs, default-off flags, protected OIDC subjects and permissions are
unchanged. Retain the four `moved` blocks in `skypilot-deployment.tf` so existing
states upgrade without replacing IAM roles or EKS access. No backend transfer or
cloud mutation is performed by the source move.

## Webhook code delivery

Code-only webhook pushes use the dedicated `Webhook Code Deploy` reusable
workflow through `Webhook Ingress Deploy`. Its main-only environment is
`adp-webhook-code-<environment>`; set `ADP_WEBHOOK_CODE_ROLE_ARN` to the
`webhook_code_role_arn` output after live admission passes. Full infrastructure,
mixed releases and the old workflow's manual dispatch remain subject to the
webhook infrastructure hold. To deliver code after separate operator preparation,
dispatch **Webhook Code Deploy** from main. Each source revision permits one
attempt; investigate its S3 receipt before choosing a new reviewed revision.

Prepare the execution ceiling with the existing operator identity. Enable
`enable_webhook_execution_boundary`, review a saved plan targeting only
`aws_iam_policy.webhook_execution_boundary`, then apply that exact plan. In the
webhook root, persist `webhook_execution_boundary_arn` in the environment overlay
and review a saved plan targeting `aws_iam_role.lambda_execution`; it must change
only the boundary attachment. The supplied ceiling preserves the existing
non-VPC webhook data APIs and restricts secret creation/tagging to tenant App
secrets. A VPC-attached webhook requires a separately reviewed ENI ceiling.

After attachment, populate the exact function/role/archive manifest and the
matching `webhook_code_lambda_targets`, `webhook_code_role_boundaries` and
`webhook_code_archive_prefix` operator inputs. Review a saved plan targeting
`aws_iam_role.webhook_code`, `aws_iam_role_policy.webhook_code_lambda` and
`aws_iam_role_policy.webhook_code_ceiling`. Live admission verifies the actual
function roles and attached ceiling before creating trust. Refuse unrelated
changes; never use these recovery inputs for an unrestricted apply. Keep remote
state locking enabled throughout, and retain the inputs for later deployments.

The code identity cannot change IAM, Lambda configuration, aliases, other
functions or Terraform state. Delivery uses immutable S3 archive versions,
optimistic Lambda revisions and verified code hashes. The source-bound receipt
is retained in S3, with CI evidence uploaded through the separate evidence role.


### Chat release prerequisite reads and GitLab fixture binding

Install `chat-release-read-rbac.yaml` and `chat-release-publish-rbac.yaml` with
the existing platform operator when upgrading the Chat release identity. Its EKS
access entry joins `adp:chat-release-read`, which can get only the named gateway
Service and the reviewed admission/RBAC prerequisite objects, and
`adp:chat-release-publish`, which can get/patch only `configmap/bedrockgateway-config`
and get/patch/watch `deployment/bedrockgateway` in `adp-gateway` so
`deploy-chat-scaledjob.sh` converges the gateway on the chat digests it just pinned
(#8086; the IAM side is `ssm:PutParameter` on the three `chat-*-digests`
parameters only). CI sets
`ADP_CHAT_VERIFY_EXISTING_CONTROLS=true`: it compares the existing platform
controls with the reviewed manifests and fails on drift, while normal platform
setup retains ownership of applying them. Release writes remain confined to the
existing agent namespace. Missing or changed controls require operator
reconciliation; the release identity cannot rewrite cluster security.

Bind `gitlab_checks_secret_arns`, `gitlab_checks_queue_arn`, and, for encrypted
fixtures, `gitlab_checks_kms_key_arns` in the retained operator inputs. Apply the
reviewed `aws_iam_role_policy.gitlab_checks` policy as part of preparing the
existing checks role. Decryption is allowed only through Secrets Manager and
only with the inventoried secret encryption contexts. Configuration resolution
now stops on AWS read failures rather than turning them into skipped live tests.
