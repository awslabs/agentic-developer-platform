# Dedicated workspace reader authority

This app-owned root owns one installation IRSA role, its read-only EKS metadata
policy, and one explicit access entry per selected existing workspace cluster.
It owns no cluster, namespace, worker role or platform resource. Its state key is
`<environment>/modules/superplane-dedicated-readers/terraform.tfstate` in the
existing ADP Terraform backend.

Trust binds the management cluster OIDC provider and exactly
`system:serviceaccount:<namespace>:superplane-dedicated-readers`. There is no
operator assumption, PassRole, IAM mutation, service policy attachment or EKS
admin policy in the runtime authority. Access entries map only to each
workspace's native `superplane:reader:<workspace-id>` group. Actual
Kubernetes delegation belongs to the native bootstrap journal.

`region` remains the management cluster's region and determines its OIDC trust.
For workspaces elsewhere, set `workspace_regions = { "<workspace-id>" = "us-west-2" }`.
Unspecified selected IDs retain the original management-region default; region
overrides for unselected IDs refuse. Workspace EKS reads and access entries use
the selected region without changing role names, resource addresses or backend.
The `workspace_readers` output includes each region for the installer input.

Plan with the authorized installation account and review the saved plan before
apply. Where an access coordinator owns IAM, hand this root, exact inputs and
saved plan to that owner. Consume its real outputs; never invent a role ID or
access-entry ARN. Existing journals and cluster infrastructure remain untouched.
See [reader installation](../../workspace_provisioning/dedicated_readers/README.md).

When the coordinator seeds installer backend or cluster inventory access, select
`installer_state_access = { role_arn = "<original-installer>", role_id = "<original-RoleId>" }`.
Import `aws_iam_role_policy.installer_backend[0]` and
`aws_iam_role_policy.installer_workspace_inventory[0]` using
`<installer-role-name>:SuperplaneDedicatedReaderState` and
`<installer-role-name>:SuperplaneDedicatedReaderWorkspaceInventory`. Require a
fresh plan with no changes to those policies. This root owns only these exact
policies; the original installer-access root retains the role and trust. Set
backend `workspace_key_prefix` to
`<environment>/modules/superplane-dedicated-readers/workspaces`; the default
state key is unchanged. No workspace or shared state access is granted.

After the reader resources exist, `installer_reader_material_access` can pin
their real auth Secret and access-entry ARNs plus the original observation
Secret ARN. It owns the exact `SuperplaneDedicatedReaderMaterial` inline policy;
import it as `aws_iam_role_policy.installer_reader_material[0]` using
`<installer-role-name>:SuperplaneDedicatedReaderMaterial` and require a fresh
zero-change plan. This grants only the selected reader metadata and credential
material operations used by maintained enrollment, without IAM administration.
