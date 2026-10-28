# Native acquisition cleanup authority

This disposable module gives the installation owner the minimum AWS access to
remove the three original bootstrap access entries and temporary Kubernetes
administrator access to revoke the original journal's Kubernetes grants. The
original actor roles, trust policies, namespace and workspace infrastructure are
retained. All four resources in this module must be destroyed before publishing
owner recovery evidence.

The normal `adp-<environment>-superplane-installer-<installation>` role remains
supported. If the protected enrollment instead names a local installation
operator, supply that existing role's exact name and immutable IAM `RoleId` as
`installer_role_name` and `installer_role_id`. Run the saved plan and apply as
that operator. The module verifies the live IAM ARN and RoleId and the current
STS account, role name and RoleId. A name alone does not authorize another role.
The owner must first verify those values against the protected enrollment and
installation receipt; this module does not replace that owner verification.

Derive `entry_arns` from the original journal's three immutable EKS access-entry
identities. Set `expires_at` no more than one hour after the plan time, review
the saved plan and apply it once. Use the unchanged native
`qualify_cleanup` / `recover_acquisition` / `collect_revoked` path to validate
expiry and revoke the original generation, then destroy this module and verify
absence of its role, inline policy, access entry and policy association.

Local tests use mocked AWS providers and do not contact AWS:

```bash
terraform init -backend=false
terraform test
```
