# Continuous runtime prerequisites

The continuous worker uses its own registered IAM service identity. A collector
cell may explicitly bind that identity in `insights_controller_id`; legacy cells
with no separate binding retain their existing single-workload behavior. The
controller may discover current selected feeds, request source verification,
admit bounded collection work, and read its own job observations. Collection
credentials, pickup, leases and result publication remain with `workload_id`, the
cell's collector. Rebinding the controller fences old admissions and readback.

Install the additive Gateway migration through the owning Gateway release before
binding an existing controller with `scripts/bind_continuous_controller.py`. That
operator command requires the existing private cell configuration, exact registered
controller ID and role ARN, and current routing revision. It verifies both actual
IAM role identities, active registry records, Product/realm/cell scope and database
roles before a routing compare-and-set. Its receipt must remain private. It cannot
create roles, grant source access, or adopt an unregistered identity.

Use the existing reviewed API Gateway service authority for
`ADP_INSIGHTS_SERVICE_GATEWAY_URL` and its `/agent` authority for
`ADP_INSIGHTS_EXPORT_GATEWAY_URL` in the AWS deployment-config snapshot. User API
URLs remain separate. Resolve and admit the service host in the existing bounded
HTTPS destination inventory. The module grants only the six required method/path
resources when continuous collection is enabled. The operator-owned workload
ceiling must independently admit that exact same-account REST API through
`insights_continuous_gateway_api_id`; its default empty value leaves access off.
Changes to the ceiling require the original owner's fresh plan and state.

Keep IAM admission separate from controller installation. After the operator
has applied and reconciled the continuous worker policy, set
`ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED=true` in the AWS deployment-config snapshot.
This preserves the admitted policy during ordinary infrastructure, emitter and
worker releases even when no controller exists yet. It does not install or start
the controller, grant a Product delegation, or authorize a source. Existing
snapshots default this setting to false. Disabling the runtime retains this
explicit admission; retiring its IAM permissions requires a separate operator
plan with admission disabled.

Continuous release additionally requires EKS Auto Mode's installed
`ApplicationNetworkPolicy` API. The module admits DNS answers for only its
configured HTTPS hostnames and ports, restricted to the emitter and worker pods.
This follows API Gateway and CloudFront address rotation; captured `/32` values
alone cannot provide durable connectivity. Origin admission and all existing
default-deny, DNS, STS and S3 rules remain in force. Missing support blocks the
optional release rather than opening unrestricted egress. Ordinary releases
with continuous ingestion disabled do not create this policy.
The controller and continuous emitter/worker Deployments select Auto Mode nodes,
where this API enforces DNS rules. Verify the existing network-policy controller
is enabled and inspect its generated PolicyEndpoints during rollout.

The protected deployment role also requires its operator-owned EKS access entry
and namespace-scoped association from [`bootstrap`](bootstrap/README.md). The
original automation backend composes that module and its `release-read` submodule,
using the exact collector cell ID and Gateway namespace/deployment. The operator
reviews and applies that Terraform plan before the protected deployment plan. It permits only
`get` of the existing Insights namespace and the named collector and Gateway
deployments; it grants no cross-namespace writes or namespace creation. The
namespace must already exist. The role also needs the bucket metadata reads in
`deployment-policy.json.tftpl` on its exact evidence bucket for Terraform's normal
refresh (including ACL, CORS, website, acceleration, request payment, logging,
lifecycle, replication and Object Lock configuration). These reads do not grant
permission to change those settings. Reconcile existing resources in
their original Terraform backend before applying these scoped changes.

The protected source verifier reads its source configuration and qualification
documents from `continuous/v1/*` in the Insights evidence bucket. With S3 Bucket
Keys enabled, these reads also require `kms:Decrypt` on the selected evidence key.
The deployment policy restricts decryption to S3 in the configured region and
the Insights bucket ARN as encryption context. Bucket Keys use the bucket ARN,
not individual object ARNs; the separate S3 object grant limits reads to the
continuous input prefix. This adds no encryption permissions or key-policy
changes. Include this read prerequisite in the operator's scoped access review
and original-backend reconciliation before protected source verification.

The controller renews eligible source-verification receipts before they expire,
using the current selected policy and owner access. Provider failure defers that
source; it does not manufacture a healthy receipt. Renewal rechecks the controller,
policy, owner and connection after the provider read. Revoked/unlinked sources
cannot be revived by this path. Existing bounded verification operations preserve
attempts and idempotency; collector job history is unchanged.

Before rollout, retain required CI, install reviewed Gateway and workload images,
verify explicit cell authorization and IAM/egress, then run the existing continuous
release with genuine source and CONT-01..06 evidence. A local API test, policy
simulation, configuration receipt or merged PR does not establish live qualification.

Continuous qualification supports two explicit provider scopes. The default
`continuous_providers=github,gitlab,jira` requires all eleven feeds, including
Jira. A GitHub/GitLab delivery pins `continuous_providers=github,gitlab` in the
accepted native delivery contract's `workflow_inputs`. Both scopes require the
GitHub and GitLab story history, pipeline, CI report and deployment feeds, plus
native ADP delivery and usage. Selecting the smaller scope does not report Jira
as passed, configure Jira, or remove an existing Jira integration.

For the GitHub/GitLab scope, both private source configuration and independent
qualification observations must contain `"providers": ["github", "gitlab"]`
and exactly the ten selected feed records. They must still bind the accepted
contract digest, current source revision and cell. All CONT-01..06 checks,
immutable workload pins, frontend verification and cleanup remain required.
The deployment context records the selected workflow input, and the qualification
summary records `providers`. The native final evaluation must match that provider
list and require each selected feed's passing, verified evidence. An old
evaluation that requires Jira will continue to block a GitHub/GitLab-only result;
changing source configuration alone cannot reduce its accepted coverage.
