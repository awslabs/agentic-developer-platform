# Engineering Insights live deployment

Development can finish before live deployment is ready. Use the existing
`insights-deploy.yml` workflow and the separate `modules/insights/platform`
state. Prepare the following once; do not restart developer stories to repair
deployment configuration.

## Deployment identity and existing state

Insights owns the deployment definitions in
[`modules/insights/bootstrap`](../../modules/insights/bootstrap/README.md). The
operator-owned `platform/automation-infra` root composes this module in its
original state, with an optional `enable_insights_deployment` switch, off by
default. It creates the dedicated
GitHub OIDC role, its module policy, and access to only the `adp-insights`
namespace in the selected cluster. Its `insights_deployment_role_arn` output
belongs in the protected environment's `ADP_INSIGHTS_DEPLOY_ROLE_ARN` variable.
The role uses the same policy emitted by `modules/insights/deploy.sh
--bootstrap-ci`; the policy includes only the Insights state lock and checksum
keys. It grants no workload IAM mutations, PassRole, or source credentials.

Set `insights_evidence_kms_key_arn` to the verified existing evidence key in the
selected account and region. Policy-only bootstrap requires the same ARN:
`deploy.sh --bootstrap-ci --env ENV --region REGION --account ACCOUNT_ID
--kms-key-arn EXISTING_KEY_ARN`. Before preparing the IAM handoff, retain private
STS, key description, tags, key policy, alias and bucket-encryption readbacks.
Verify that the exact `alias/adp-ENV-insights-evidence` and bucket encryption
reference that key, and record the existing key-policy principals and hash.

The deployment role can read that key and enable its rotation. Alias creation
authorizes both that exact alias and that exact key; alias deletion is limited
to that alias. It cannot create keys, change key policies or tags, repoint
aliases, or delete keys. Key creation and administration stay operator-owned;
preserve every existing key-policy principal. Reconcile an existing key and
alias into their owning state before a fresh deployment plan. A fresh environment
needs operator key provisioning first; widening the deployment role is not a
bootstrap fallback.

The module also owns workload ceilings and the optional `release-read` Terraform
submodule for prerequisite Kubernetes roles and bindings. Enable the latter with
`enable_insights_release_read`, `insights_collector_cell_id`, and the exact
`insights_gateway_workload`. Existing namespace and collector/Gateway deployments
are prerequisites; these roles grant only named-resource reads. See the bootstrap
README for preserved addresses and exact import formats.

Use the original automation backend and existing operator configuration. Review
a fresh plan before applying. If an access coordinator creates a prerequisite
outside that backend, import its exact address before planning again. Never
replay a saved create plan after coordinator application.
If the backend reports a checksum mismatch, reconcile its object version,
serial and resource inventory with the backend owner first. Do not overwrite
the stored digest or use a local bootstrap state as the deployment backend.

Emitter/distiller roles and their boundaries may already exist in the Insights
backend. Read both state and live IAM before creating or importing anything.
The operator must reconcile required workload policies and their immutable
ceilings before a workflow applies an application change. The worker's separate
role, boundary and optional ECR repository are also required before its first
release; the deployment role cannot grant these permissions to itself.

## Workflow configuration

Deployment uses explicit `workflow_dispatch`, from an admitted flow or an
authorized operator. Merging module changes runs CI but cannot start an
infrastructure apply. An unresolved flow target remains blocked until its
existing admission and release prerequisites are satisfied.

Allow only the default `main` branch in `adp-insights-deploy-dev`, with no added
reviewer gate. Production remains separate and requires its own approval.
Verify the deployment runner's existing workflow restriction includes
`insights-deploy.yml`.

Keep only the existing `ADP_INSIGHTS_DEPLOY_ROLE_ARN` and `ADP_DEPLOY_REGION`
bootstrap selectors in the protected GitHub environment. The workflow needs
them to obtain its OIDC deployment identity before accessing AWS; they grant no
ambient credential fallback. All module settings below come from the account's
SSM Parameter Store entry `/adp/ENV/insights/deployment-config`.

Create that parameter as a nonsecret `String` JSON document with these fields:
`schema_version` (integer `1`), `account_id`, `region`, `environment`, and
`settings`. The target fields must match the authenticated account and selected
environment. New snapshots contain exactly the 29 names listed in
`modules/insights/scripts/read_deployment_config.py`, including the continuous
image/revision, frontend receipt, workload, source configuration and checks
references. Existing 27-setting snapshots can still run ordinary release stages;
continuous release also requires the service and export authority URLs. Partial
service-authority snapshots are rejected. Values are strings; booleans use
`"true"`/`"false"`, and the two maps
use JSON-encoded object strings. Explicit empty continuous references may be
stored during preparation, but block the continuous stage. The existing
preflight still verifies the actual images, source bindings and native evidence.

Use verified resources for these settings:

| Variable | Value to verify |
| --- | --- |
| `ADP_INSIGHTS_ROLE_BOUNDARIES` | Exact emitter/distiller role-to-boundary map; add worker-reader only after its admission |
| `ADP_INSIGHTS_ENABLE_WORKER_REPOSITORY` | Explicit approval for the optional worker repository |
| `ADP_INSIGHTS_ENABLE_COLLECTOR_REPOSITORY` | Preserve the separately enabled persistent Go collector image repository |
| `ADP_INSIGHTS_GATEWAY_URL`, `ADP_INSIGHTS_PROFILE_URL`, `ADP_INSIGHTS_CATALOG_URL` | Real HTTPS authority and source endpoints |
| `ADP_INSIGHTS_SERVICE_GATEWAY_URL`, `ADP_INSIGHTS_EXPORT_GATEWAY_URL` | IAM service API authority and delegated-export authority, including their respective deployed prefixes |
| `ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES` | Verified exact destination addresses for those origins |
| `ADP_INSIGHTS_ADMISSION_ENABLED` | Explicitly enable sealed uploads after reviewing the emitter/worker policies |
| `ADP_INSIGHTS_DATASET_PUBLICATION_ENABLED` | Enable immutable dataset publication; does not start collection |
| `ADP_INSIGHTS_STORY_TRACE_ENABLED` | Enable the worker story reader after history publication is ready |
| `ADP_INSIGHTS_WORKER_CURSOR_SECRET_NAME` | Existing `adp-insights` Secret with a random `cursor-signing-key`; no secret values in workflow variables or Terraform |

Keep credentials in their existing secret stores; this parameter contains only
configuration and secret references. Write from a private configuration file,
using the authorized operator profile, for example:

```bash
aws ssm put-parameter --name "/adp/${ENVIRONMENT}/insights/deployment-config" \
  --type String --value file:///private/insights-deployment-config.json \
  --region "$AWS_REGION"
```

Use Standard tier up to 4 KiB, or explicitly select Advanced for a document up
to 8 KiB. For an existing parameter, review its current version before updating
with `--overwrite`; retain the previous version for recovery. The automation
state owner must apply the exact `ssm:GetParameter` resource added to the
Insights deployment policy. The deployment role gets no parameter write or
secret access. Verify the live role policy; a merged template alone does not
install permissions.

After OIDC and the SSM account check, the loader reads one atomic parameter
snapshot. Missing access, wrong target, duplicate/unknown keys, invalid values,
or incomplete continuous settings stop deployment. It never falls back to
GitHub module variables. The workflow retains a receipt containing the parameter
name, version and SHA-256, including when later preflight fails, without
publishing the configuration values. Settings are exported only into the
temporary job environment used by the existing deployment scripts.

The Gateway base URL may include its deployed API prefix, for example
`https://gateway.example/api`. Profile uses the same base; catalog additionally
uses its `/v1/catalog` prefix. Egress admission still names the HTTPS **origin**
and exact destination addresses, not the URL path.

Admission-enabled workers need writes to the registry's `uploads/` and
`quarantine/` subpaths because the story publication route seals tracker records
through the existing upload implementation. They do not need writes to registry
facts or cursors. Include these exact subpaths in the reviewed worker ceiling;
the application policy adds them only when admission is enabled. Neither service
needs object deletion or KMS administration.

The optional Gateway ConfigMap template is
`modules/insights/k8s/gateway-runtime.yaml`. Its flags are initially false and its
reader URLs select only the private worker Service. An authorized operator applies
it in `adp-gateway` after worker readiness, then restarts the Gateway to load it.
The Gateway manifest references it optionally, so core installations need no
Insights resources and normal Gateway upgrades preserve the module's settings.
Set `INSIGHTS_ADMISSION_ENABLED=true` in that ConfigMap when publication is
authorized. The Gateway exposes `/internal/v1/stories/publish` and
`/internal/v1/pipelines/publish` through the private cluster Service. These routes
verify the native job's publication token and forward only to the private
Insights worker, which rechecks source authority before admitting the batch.
Set `INSIGHTS_STORY_PUBLISH_URL` and `INSIGHTS_PIPELINE_PUBLISH_URL` in the same
ConfigMap to those paths under `http://bedrockgateway.adp-gateway.svc.cluster.local`.
The worker's `INSIGHTS_PUBLICATION_GATEWAY_URL` uses that same private Service
for the publication-authority callback. The public frontend edge deliberately
denies `/internal/*`; do not remove that deny to support collection. The collector
cell permits only Gateway pods in `adp-gateway` on Service port 80 and container
port 8080 for this handoff. The Insights root also derives the cluster DNS
resolver from the EKS Service CIDR, allowing DNS on clusters whose resolver is
managed outside workload namespaces.
The publisher accepts plaintext only for this exact cluster Service; externally
configured destinations still require HTTPS. Current job-token, source-grant,
tenant, Product and lease checks apply on every path.

Staging cleanup runs only after durable admission. An S3 cleanup denial is
reported as deferred cleanup, preserving the committed receipt and retry
behavior. It does not require expanding the worker's permissions to delete data.

## Continuing collection after the POC

The persistent collector reuses `modules/insights/poc/devlake/infra` and the Go
worker built by `modules/connectors/devlake/scripts/build.py --component worker`.
It does not resume a completed POC campaign. Enable `enable_collector_repository`
in the Insights root, publish the verified image there, and retain its digest
before planning a collection cell. Repository creation does not start a worker.

Each cell retains its own backend at
`ENV/modules/insights/devlake/cells/CELL_ID/terraform.tfstate`. Use the actual
registered cell UUID throughout. Migrate an isolated database on the existing
IAM-enabled RDS instance with the pinned schema and `cell_grants.checked_roles`;
verify the distinct migrator, writer and reader identities over verified TLS.
The writer and reader must not own tables or change migration receipts.

For a new cell, `manage_worker_boundary=true` makes its exact SQL-user and
Gateway-callback ceiling available in the same Terraform root. The operator
applies these three IAM prerequisites: `aws_iam_policy.worker_boundary[0]`,
`aws_iam_role.worker[0]`, and `aws_iam_role_policy.worker_database[0]`. If an access
coordinator applies them, import each into that cell's original backend before
a fresh plan; never replay the saved create plan. Existing cells can continue
using their external `worker_role_boundary_arn` unchanged.

Register the live IAM role as an internal service, initialize the selected
Product/Project policy realm with `cell_registry.py --initialize-private-realm
--config PRIVATE_CONFIG --output PRIVATE_RECEIPT`. This creates only an absent
revision-one private realm and refuses conflicting policies. It preserves the
requirement to recheck current Product membership and source access on export.
Then use `cell_registry.py` without that flag to verify the registered
worker, SQL identities and active cell. Install the cell's CA ConfigMap and
`config.json` Secret. The configuration contains the native Gateway URL, region,
cell references and database usernames; source credentials remain broker-owned.
Apply a fresh reviewed cell plan only after native admission is ready. An enabled
cell starts one worker that polls the existing collection-job API.

Before starting that worker, run `modules/insights/scripts/verify-collector-runtime.py`
in a temporary pod using the cell's service account, mounted CA and configuration.
Pass the configuration path and set `EXPECTED_ROLE_ARN` to the registered role.
Use a new cell with no jobs: pickup does not claim work, but can retire invalid
existing jobs. The probe verifies the real IRSA identity, both IAM/TLS SQL
connections, writer/reader privilege separation and Gateway authentication.
Exit 2 reports the exact Gateway gate; it is not successful runtime acceptance.
Keep the redacted result privately and remove the temporary pod after verification.

Use the Product's current native collection-grant and collection-job APIs to
select source bindings. Infrastructure installation alone does not grant source
access. Verify a real sealed batch, its publication receipt, stored objects, and
the currently authorized read path before declaring live collection complete.

Enable the Gateway's `feature-devlake-connectors` and
`devlake-collection-enabled` settings under `/adp/ENV/gateway/` in SSM as well as
the native module admission. This preserves the selection on a later Gateway
deployment. Collection through registered native bindings can leave both
`connector-profile-discovery-url` and `connector-profile-discovery-consumer`
unset; configuring the optional discovery service requires both values.

Publication also requires an unexpired `purpose=export` grant for the same
source revision, cell, consumer and granting owner as collection. Create it
through the existing collection-grant API before the job starts; a collection
grant alone does not authorize export. The story broker records policy
identities from the actual verified provider pages, preserving native revision
identities and existing revocations. Collection success proves a sealed SQL
batch. Story admission and general history dataset publication are separate:
use the worker's authenticated `/internal/v2/datasets/publish` with committed
admission IDs and `include_history=true`, then verify the immutable objects,
published pointer and Product trace API. This manual test does not establish an
unattended schedule.

An address list captured from public API DNS is not durable egress configuration:
the endpoint can rotate between pod starts. Verify resolution and connectivity
from the workload's network. A temporary, TLS-verified host pin can isolate that
problem during testing, but needs replacement with maintained egress routing
before claiming unattended operation.
The continuous release uses the existing EKS Auto Mode
`ApplicationNetworkPolicy` API to follow the admitted HTTPS hostnames through
DNS rotation. It removes the static registry-address allow path while active
and schedules the affected workloads on Auto Mode nodes. Verify the network
policy controller and generated PolicyEndpoints before accepting connectivity;
see [continuous runtime prerequisites](../../modules/insights/continuous-runtime.md).

Set `ADP_INSIGHTS_STORY_TRACE_ENABLED=true` in the protected frontend deployment
environment only after enabling the backend reader. Both maintained GitHub
frontend build paths pass it to the existing UI feature flag. Direct source
frontend deployments use the same environment variable; it defaults to false.
For prebuilt releases, include `VITE_INSIGHTS_STORY_TRACE_ENABLED` in the reviewed
runtime configuration instead of rebuilding the artifact.

Preserve the protected L5 receiver parameters read by `deploy.sh`. Verify their
availability without printing credentials or replacing missing configuration
with defaults. A Terraform plan failure identifies a prerequisite; it is not a
reason to remove a permissions boundary or disable TLS verification.

## Target registration and shared release

Bind `adp-dev-insights` to the verified environment connection and exact
cluster/namespace, and include that connection in the accepted flow policy.
Preserve active developer work, completed stories, limits and readiness gates
when previewing this policy amendment.

The target stays unresolved until its deployment prerequisites and immutable
image inputs are verified. Pin the reviewed workflow revision, source revision
and permitted image digests. The allowed service stages are emitter, worker and
distiller. Do not treat an infrastructure-only run or a zero-replica deployment
as live acceptance.

After the source-selection and GitHub Actions stories merge, use one coordinated
release for the live checks. The existing owner readiness gate selects the real
source scope. Verify ready workloads, source reconciliation, tenant isolation,
publication and pointer recovery, and the Product view on that release. Retain
the existing human evaluations; configuration does not answer them.
