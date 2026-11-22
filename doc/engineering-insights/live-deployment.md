# Engineering Insights live deployment

Development can finish before live deployment is ready. Use the existing
`insights-deploy.yml` workflow and the separate `modules/insights/platform`
state. Prepare the following once; do not restart developer stories to repair
deployment configuration.

## Deployment identity and existing state

The operator-owned `platform/automation-infra` state has an optional
`enable_insights_deployment` switch, off by default. It creates the dedicated
GitHub OIDC role, its module policy, and access to only the `adp-insights`
namespace in the selected cluster. Its `insights_deployment_role_arn` output
belongs in the protected environment's `ADP_INSIGHTS_DEPLOY_ROLE_ARN` variable.
The role uses the same policy emitted by `modules/insights/deploy.sh
--bootstrap-ci`; the policy includes only the Insights state lock and checksum
keys. It grants no workload IAM mutations, PassRole, or source credentials.

Use the original automation backend and existing operator configuration. Review
a fresh plan before applying. If an access coordinator creates a prerequisite
outside that backend, import its exact address before planning again. Never
replay a saved create plan after coordinator application.

Emitter/distiller roles and their boundaries may already exist in the Insights
backend. Read both state and live IAM before creating or importing anything.
The operator must reconcile required workload policies and their immutable
ceilings before a workflow applies an application change. The worker's separate
role, boundary and optional ECR repository are also required before its first
release; the deployment role cannot grant these permissions to itself.

## Workflow configuration

Allow only the default `main` branch in `adp-insights-deploy-dev`, with no added
reviewer gate. Production remains separate and requires its own approval.
Verify the deployment runner's existing workflow restriction includes
`insights-deploy.yml`.

Configure these protected environment variables from verified resources:

| Variable | Value to verify |
| --- | --- |
| `ADP_INSIGHTS_DEPLOY_ROLE_ARN` | Dedicated role from the automation state |
| `ADP_DEPLOY_REGION` | Selected cluster and backend region |
| `ADP_INSIGHTS_ROLE_BOUNDARIES` | Exact emitter/distiller role-to-boundary map; add worker-reader only after its admission |
| `ADP_INSIGHTS_ENABLE_WORKER_REPOSITORY` | Explicit approval for the optional worker repository |
| `ADP_INSIGHTS_GATEWAY_URL`, `ADP_INSIGHTS_PROFILE_URL`, `ADP_INSIGHTS_CATALOG_URL` | Real HTTPS authority and source endpoints |
| `ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES` | Verified exact destination addresses for those origins |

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
