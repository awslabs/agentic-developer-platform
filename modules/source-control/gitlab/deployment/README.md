# GitLab deployment identity

The `infra` root owns the GitLab module's GitHub OIDC deployment role. Use a
separate backend key such as `<environment>/modules/gitlab-deployment/terraform.tfstate`.
Provide the exact `account_id`, `aws_region`, `environment`, and `repository`.
It reuses the account's existing GitHub OIDC provider and creates one role with
**no service permissions**. Review and apply its saved plan through the account's
IAM coordinator.

Before use, create the GitHub environment returned by `protected_environment`
with a custom deployment branch rule permitting only `main`. Set its
`ADP_DEPLOY_ROLE_ARN` to `deployment_role_arn` and `ADP_DEPLOY_REGION` to the
reviewed region. The three GitLab delivery workflows use this environment. The
environment rule is essential: the OIDC environment subject does not encode the
branch. Preserve any separately required deployment approval gates.

The instance root owns registrar permissions and token resource policies. Set
its `runner_registrar_role_name` to `deployment_role_name` and include the exact
ARN in its reviewed `runner_registrar_admin_role_arns`. Keep portal operators
unchanged: registrar authority must not exempt the deployment role from the
gateway signing-key denial. Use real secret ARNs produced by that root; never
guess suffixes. The CA exporter remains a separate identity. Update
its existing root's `trusted_operator_role_arns` only after this role exists, and
review the exact exporter AssumeRole grant separately. Set the optional
`ca_exporter_role_name` to the existing exporter name to prepare that one-policy
plan; the default empty value keeps the initial setup permissionless. Both sides
of this delegation need review: the exporter root owns trust, and this root owns
the exact `sts:AssumeRole` grant.

This identity setup does not grant IAM writes, PassRole, Kubernetes access or
permission to deploy infrastructure. Those need reviewed plans with actual
resource bindings. Retain the original instance, exporter, builder and runner
state keys. Do not replay their earlier creation plans. Configuring this role
alone is not proof of registration, working CI or live qualification.
