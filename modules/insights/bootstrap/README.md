# Insights bootstrap Terraform

Insights owns the Terraform definitions for its deployment identity, inline
deployment policy, EKS entry and namespace association, workload permission
ceilings, and prerequisite Kubernetes roles/bindings. The existing
`platform/automation-infra` root composes these modules using the operator's
providers and original backend. This source move does not transfer state between
backends or change role names, trust, permissions, or default enablement.

| Definition | Source | Existing state owner |
| --- | --- | --- |
| GitHub deployment role, inline policy, EKS access | `deployment.tf` | Automation backend |
| Emitter and worker permission ceilings | `workloads.tf` | Automation backend |
| Named prerequisite reads | `release-read/main.tf` | Automation backend, after adoption |
| Emitter, distiller and worker roles/policies | `../platform/identity.tf` | Insights workload backend |

Bootstrap runs with the existing operator identity before a protected Insights
release. The release role cannot create its own IAM permissions or EKS entry.
The GitHub deployment path, native release gates, and workload state remain the
same. `deploy.sh --bootstrap-ci` is still a policy preview, not an IAM apply.

## Inputs and provisioning order

Keep the original automation root's complete private inputs, account, cluster,
repository, region, provider settings, and backend locking configuration. Its
existing `enable_insights_deployment`, `insights_evidence_kms_key_arn`,
`enable_insights_workload_ceilings`, and `insights_continuous_gateway_api_id`
inputs now pass to this module. Existing root outputs remain compatible.
The KMS key must already exist in the verified account and region. Continuous
service invocation stays disabled when no exact API ID has been admitted.

Set `enable_insights_release_read = true` only with the deployment identity
enabled and the existing namespace, collector and Gateway verified. Supply
`insights_collector_cell_id` and `insights_gateway_workload` (one exact
`namespace/deployment`). The root configures Kubernetes from the selected EKS
cluster and obtains the operator's token through the AWS CLI. Use the same
verified AWS profile for Terraform and that CLI; no ambient kubeconfig is used.
Ordinary automation runs leave this switch false and need no Kubernetes access.

For teardown, first set `enable_insights_release_read = false` while keeping
`enable_insights_deployment = true`, and apply the reviewed RBAC removal. The
deployment switch retains the cluster connection needed to delete those objects.
Only then disable the deployment identity. Do not remove its provider connection
in the same plan as the Kubernetes resources that still need it.

The RBAC submodule creates six resources bound only to
`adp:insights-release-read`: a ClusterRole/Binding permitting `get` of the existing
`adp-insights` namespace, and two Role/Binding pairs permitting `get` of the
selected collector and Gateway Deployments. It cannot create namespaces, list
workloads, read Secrets, or write across namespaces. Its names match the earlier
preview manifest so existing objects can be imported without replacement.

## Existing state and adoption

The root retains five `moved` mappings. For already tracked resources, Terraform
preserves each index/key and moves only its address:

| Previous address prefix | Destination prefix |
| --- | --- |
| `aws_iam_role.insights_deployment` | `module.insights_bootstrap.aws_iam_role.insights_deployment` |
| `aws_iam_role_policy.insights_deployment` | `module.insights_bootstrap.aws_iam_role_policy.insights_deployment` |
| `aws_eks_access_entry.insights_deployment` | `module.insights_bootstrap.aws_eks_access_entry.insights_deployment` |
| `aws_eks_access_policy_association.insights_deployment` | `module.insights_bootstrap.aws_eks_access_policy_association.insights_deployment` |
| `aws_iam_policy.insights_workload_ceiling` | `module.insights_bootstrap.aws_iam_policy.insights_workload_ceiling` |

For a scoped migration plan, include both the old and destination addresses in
its targets; Terraform rejects targets that exclude a moved source.

Mappings cannot adopt resources created outside state. Read live resources and
the original backend inventory first, then import only missing objects at the
destination addresses. Use private import blocks and exact verified IDs:

| Destination suffix under `module.insights_bootstrap` | Import ID |
| --- | --- |
| `aws_iam_role.insights_deployment[0]` | Existing role name |
| `aws_iam_role_policy.insights_deployment[0]` | `ROLE_NAME:insights-module-deployment` |
| `aws_eks_access_entry.insights_deployment[0]` | `CLUSTER_NAME:ROLE_ARN` |
| `aws_eks_access_policy_association.insights_deployment[0]` | `CLUSTER_NAME#ROLE_ARN#POLICY_ARN` |
| `aws_iam_policy.insights_workload_ceiling["emitter"]` or `["worker-reader"]` | Exact existing managed policy ARN |

For existing RBAC objects, destinations are under
`module.insights_release_read[0]`:

| Destination suffix | Import ID |
| --- | --- |
| `kubernetes_cluster_role_v1.namespace` | `adp-insights-release-read` |
| `kubernetes_cluster_role_binding_v1.namespace` | `adp-insights-release-read` |
| `kubernetes_role_v1.prerequisite["collector"]` and matching `kubernetes_role_binding_v1` | `COLLECTOR_NAMESPACE/adp-insights-release-read` |
| `kubernetes_role_v1.prerequisite["gateway"]` and matching `kubernetes_role_binding_v1` | `GATEWAY_NAMESPACE/adp-insights-release-read` |

Do not import an object that is already tracked under an old address or another
backend. Reconcile original-owner locking, lineage, serial and inventory before
any state operation. A checksum mismatch is not permission to overwrite the
digest, disable locks, replace state, or replay an old create plan.

First produce an adoption/move plan against the live baseline with no AWS or
Kubernetes changes. If this checkout also contains pending policy changes, keep
them separate from adoption using the verified baseline in a private working
copy. After adoption, produce a fresh scoped access plan; preserve older unapplied
automation drift. Reject resource deletion, replacement, trust broadening, or
unrelated changes. Local preview state and saved pre-adoption plans are never
apply inputs. Retain the state readback and plan evidence with the backend owner.

After the reviewed bootstrap apply, verify EKS entry/group, namespace scope,
exact RBAC rules and live policies. Then use the protected Insights workflow to
prove real OIDC configuration reads and Terraform refresh. Complete the runtime
release and source-to-UI end-to-end checks separately; bootstrap tests establish
permission contracts, not a working live deployment.
