# AWS-owned workflow configuration

Superplane build and deployment workflows load non-secret settings from SSM,
after exchanging GitHub OIDC for their existing role. They do not read GitHub's
environment-variable API. GitHub protected environments and their approval rules
remain in effect; this change moves configuration, not authorization.

The shared `aws-workflow-config` action resolves the AWS account using STS metadata
and derives the existing `adp-<environment>-...` role name. An explicit account
input supports a runner in a different AWS account. The bootstrap region defaults
to `us-east-1`; supply the existing region when deploying elsewhere. The action
then uses the existing trusted identity action, reads one exact SSM parameter,
and checks account, role, region, repository and environment before exporting
settings. Ordinary runners do not receive SSM or deployment permissions.

The app-owned module is composed by `platform/automation-infra` in its existing
backend. Each configured profile adds one String parameter and one policy granting
only `ssm:GetParameter` on that parameter to its existing role. The related checks
configuration is platform-owned. No roles, secrets or clusters are created.

## Installation and cutover

1. Add `superplane_workflow_values` and `checks_workflow_values` to the existing
   private automation inputs. Preserve the original inputs and backend. Values
   contain configuration or secret references only; keep credentials in Secrets
   Manager. The supported keys are enumerated in
   `.github/scripts/aws_workflow_config.py`.
2. Verify current role names and builder resources in AWS. An absent role or
   unavailable builder is not repaired by inventing a configuration value.
3. Review and apply the configuration additions with the original Terraform
   root. Do not apply a configuration-only input file as a replacement for the
   installation's full input set. Preserve these added inputs for future plans.
4. Verify the stored records and exact IAM reads, then merge the workflow cutover.
   Run **Superplane AWS configuration check** for build, deployment and checks.
   It reports the SSM version using the real OIDC role and launches no workloads.
5. Retire old GitHub variables only after every consumer has migrated and the
   real reads pass. Shared variables can still serve other ADP workflows; removing
   them prematurely would break those consumers.

Records live at `/adp/<environment>/superplane/workflow-config/<profile>` for
`superplane-build`, `superplane-deploy` and optional `superplane-infra`.
Checks use `/adp/<environment>/automation/workflow-config/checks`.
The infrastructure profile requires an already-installed infrastructure role;
it does not activate or recreate a retired role.

The installation document referenced by `SUPERPLANE_DEV_INSTALL_ENV_S3_URI` stays
in the existing private S3 state bucket. Its original validation and deployment
gates still apply. Publishing configuration does not establish that a runtime
release, migration or GPU workload has succeeded.
