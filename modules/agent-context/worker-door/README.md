# Optional worker Door

The worker Door provides authenticated stored-content access for protected agent
runs. Select it when worker execution needs Door mediation and the full
agent-context module is absent. It deploys the real Door, its PostgreSQL ACL
schema and private content storage. Source search, semantic search, ingestion,
vectors, LiteLLM and Neptune remain separate capabilities.

The installer owns eighteen resources in
`<environment>/modules/worker-door/terraform.tfstate`. It refuses an existing full
agent-context state, an unowned namespace or bucket, foreign database ownership,
unrelated IAM attachments, and deletion or replacement of retained resources.
It never enables worker authority or admits a run.

## Install

When the context-mcp builder is absent, prepare it from the committed release
source and the already-confirmed account:

```bash
python3 modules/agent-context/scripts/prepare-worker-door-build.py \
  --account 123456789012 --env test --region us-east-1 \
  --work-dir /private/worker-door-builder-preview --plan-only
```

This named stage targets only `module.images_build` in the original
`<environment>/modules/agent-context/terraform.tfstate` backend. It selects
`context-mcp`, preserving the original ECR, lifecycle-policy and CodeBuild
addresses, and reuses the platform-owned image-build role. The saved plan must
contain exactly those three resources and no IAM or runtime resources. The
private handoff records the exact role and `codebuild.amazonaws.com` PassRole
prerequisite. Existing full installations retain all five image builders by
default; this selected preparation refuses full-module state or unowned name
collisions. It does not import or take ownership of the platform role.

After reviewing that scope and its access prerequisite, rerun in a fresh
private directory without `--plan-only`. Preparation creates only the builder;
it does not start a build. From the same committed release checkout, run the
canonical source-isolated image build:

```bash
SOURCE_SHA="$(git rev-parse HEAD)" \
  ADP_RELEASE_BUILD=true AWS_REGION=us-east-1 \
  STATE_BUCKET=adp-terraform-state-123456789012 \
  bash platform/scripts/codebuild-run.sh adp-test-agent-context-context-mcp-build
```

The build archives the selected commit and publishes only its full SHA tag;
it never overwrites `latest` or a short tag in the immutable repository. Resolve
the completed build's digest from ECR. For an already published source commit,
verify and reuse its immutable digest instead of rebuilding that tag.

Build the context-mcp image from the selected release source. That image packages
the Door, the bounded database bootstrap and the canonical Alembic migrations.
The target ECR repository must contain its immutable digest tagged with that
exact source commit. Mutable tags, default Python images and placeholder
artifacts are refused.

Use the already-confirmed `AWS_PROFILE`, a fresh private evidence directory and
the canonical deployment authorization:

```bash
python3 modules/agent-context/scripts/deploy-worker-door.py \
  --account 123456789012 --env test --region us-east-1 \
  --image 123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-test-agent-context-context-mcp@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --work-dir /private/worker-door-preview --plan-only
```

The digest above is a format example; replace it with the verified image digest.
The installer discovers the original platform and gateway states, binds the live
EKS and RDS identities, and reads only the prepared workers' public verification
keys. It generates a saved plan and fully materialized IAM handoff. It preserves
the current source and backend bindings and keeps raw evidence private. Portable
environment overlays may coexist with the committed executable source.

The four IAM prerequisites are two exact service-account roles and their inline
policies. The runtime role accesses only the dedicated RDS database user and its
own content bucket. The bootstrap role has `rds-db:connect` for the original RDS
master user. The installer verifies that username, endpoint and database resource
ID against the original gateway state and live RDS metadata before planning and
again before applying. Role creation also needs the exact planned tags. No
PassRole or master-secret access is required.

Complete the gateway's RDS IAM bootstrap first. It grants the master user
`rds_iam`, after which PostgreSQL requires IAM authentication for that user and
rejects password login. Door generates an IAM token inside the bootstrap Job and
uses certificate-verified TLS. No token or password enters Terraform or Job logs.

### Prepare network enforcement explicitly

The Door requires EKS Auto Mode network-policy enforcement. GitLab hosting alone
does not select it. Enabling it activates every existing NetworkPolicy in the
cluster, so this is an explicit, reviewed prerequisite of protected worker
execution. The portable preparation command works in the already-confirmed
customer account and retains the original platform backend:

```bash
python3 modules/agent-context/scripts/prepare-worker-network.py \
  --account 123456789012 --env test --region us-east-1 \
  --work-dir /private/worker-network-preview --plan-only
```

Review `network-policy-review.json`, including selected live pods, namespaces,
NodeClass configuration and any pods deliberately isolated without egress. The
ADOT collector must already have its canonical DNS/HTTPS egress policy. The
prepull DaemonSet may deliberately have no egress because its container only
sleeps; verify the live command before accepting that case. This review never
adds a permissive policy. The receipt records the canonical inventory hash.

The saved Terraform plan must change only
`module.eks.kubernetes_config_map.amazon_vpc_cni[0]`, in the original
`<environment>/platform/terraform.tfstate`. The stage uses the same exact object
guard as the existing scoped workflow, retains live cluster access and capacity
inputs, and refuses IAM changes, unrelated drift or an unowned ConfigMap. It
does not modify the workflow's original account guard or shared NodeClass.

After reviewing the plan and inventory under the deployment authorization,
rerun in a fresh private directory with
`--reviewed-inventory-sha256 <hash-from-preview-receipt>` instead of
`--plan-only`. It replans and refuses if the live inventory changed. It verifies
the original state and same saved plan immediately before apply, then checks
retained platform resources and PolicyEndpoint coverage for the reviewed policy
owners and selected running pods. Policies without eligible live pods are
recorded as unexercised. A fully consistent enabled controller is verified
without another apply; an otherwise unchanged controller with a stale retained
setting uses the guarded saved plan to repair only that output. Complete positive/negative
traffic and fresh telemetry checks before treating worker isolation as qualified.

For an explicitly authorized rollback after a connectivity regression, use the
same sequence with `--rollback` in both commands. Only deletion of the exact
owned ConfigMap is permitted by the separate rollback guard. This disables
enforcement; it does not remove NetworkPolicies or alter worker admission. No
rollback occurs automatically on a failed verification.

If prerequisites are provisioned by an access coordinator, use
`--iam-import-manifest /private/door-imports.json --import-only`. The manifest
contains `schema_version: 1`, the handoff's exact `account_id`, `region`,
`environment`, `principal_arn` and `backend`, plus an `imports` array of selected
entries copied unchanged from the handoff's `resources`. The installer verifies
every live document before importing, preserves the original plan and generates
a fresh plan. Imported IAM must require no API mutation. Import-only always
stops before infrastructure apply.

When upgrading an earlier Door bootstrap that used the master password, its
preview materializes the exact `aws_iam_role_policy.bootstrap` update from
secret-read access to the database-user connection permission. Have the scoped
IAM owner provision that permanent policy, then generate a fresh plan with no
IAM API changes. Keep the existing role and original state; do not grant operator
IAM editing, change the gateway master credentials or remove `rds_iam`. The
`--require-no-iam-changes` apply gate refuses an unprovisioned policy change.

Re-run in another fresh private directory without planning or import flags to
apply a freshly reviewed plan. Add `--require-no-iam-changes` after coordinator
imports. Complete the explicit network preparation above before applying. The
database bootstrap, migrations and Door rollout run
in dependency order and fail on errors. The database role has no administrative
privileges; PostgreSQL 16's explicit SET requirement is granted only from the
RDS master to that owned application role, never in the reverse direction.

The installer checks real ACL-schema readiness, immutable running pod images,
private bucket protections, exact IAM documents and retained platform/gateway
state. A **ready** receipt establishes service readiness. Complete the native
[worker qualification](../../../docs/security/terraform-worker-rollout.md)
with an authorized positive data fixture, identity substitution denials and
observed network enforcement before admitting workers. An empty successful
query or health endpoint alone does not qualify the runtime.

## Test environment

CI runs on the required ARC pool with `pgserver==0.1.4`, a real PostgreSQL16
binary using an owned temporary data directory and Unix socket. Missing runtime
support fails the tests. The suite asserts the server version, native
`gen_random_uuid()`, non-superuser master privileges, bootstrap retries, the
canonical Alembic chain, foreign-owner refusal and fixture cleanup.

That package omits pgcrypto. The fixture explicitly reuses the gateway migration
tests' single extension DDL shim and preinstalls it in the disposable database;
only PostgreSQL's native UUID function is required by these migrations. A guard
rejects new pgcrypto function dependencies. This CI fixture does not verify real
pgcrypto extension installation. Check that separately with a full PostgreSQL
distribution and during the target RDS migration. No installer or migration
source is changed for the test environment.

## Retention and cleanup

Retain the original backend and evidence. Stop admission and prove no worker or
gateway consumers before reviewing cleanup from that same backend. Content
storage has `force_destroy=false`; deleting populated storage requires the
existing explicit data-deletion scope. Removing Kubernetes/IAM infrastructure
does not drop the shared RDS database or its role. Any later schema removal or
migration to the full agent-context module requires a concrete, reviewed data
operation. The installer never modifies retained connections or source
repositories and never silently adopts the full module's resources.
