# Optional Superplane workspace state access

Core installation grants no cross-account access to the Terraform backend.
Its bucket policy requires TLS, and S3 Block Public Access stays enabled.

Before enabling a reviewed cross-account Superplane workspace, configure
`superplane_workspace_state_grants` in the platform environment inputs. Each
entry binds one existing IAM role to one organization and workspace. Use the
role selected by the workspace execution configuration and verify its ownership
and trust before applying. Role-name patterns and wildcard accounts are refused.

For example, replace these fictional identifiers with the reviewed target:

```hcl
superplane_workspace_state_grants = {
  reviewed_workspace = {
    role_arn     = "arn:aws:iam::123456789012:role/ADP-Agent-example"
    org_id       = "example-org"
    workspace_id = "example-workspace"
  }
}
```

The grant permits bucket metadata reads, listing that workspace's backend
prefixes, and reading/writing/deleting its exact `terraform.tfstate` key under
`<environment>/modules/superplane-workspaces/v2/<org_id>/<workspace_id>/`.
Other organizations, workspaces and platform state keys are outside the grant.
The role's identity policy and any required lock-table or encryption-key access
must independently permit the reviewed operation. This setting does not enable
Superplane or establish a successful cross-account workspace deployment.

Explicit grants are retained in the private release configuration for later
portable upgrades. The policy keeps its existing Terraform address. Upgrading from the previous
wildcard policy replaces its broad grants; configure reviewed workspace entries
before that upgrade if existing consumers need access. Review the saved plan
and verify the affected workspace operations after applying. Never disable Block
Public Access to accept a wildcard policy.
