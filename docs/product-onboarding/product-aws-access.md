# Shared AWS access in a Product

An AWS connection created in Product Profile belongs to that Product. Current
members of its assigned team can request temporary AWS sessions. Authorized
agents use the Product and Project recorded for their execution. Personal AWS
connections in Settings keep their existing ownership and trust rules.

## User experience

In **Product → Profile → Add AWS account**, create a shared role with Read-only
or Deploy access. The AWS administrator can open CloudFormation or download the
same setup package. Verify the connection after applying the setup, then select
the account for the Product's Dev, Test, Prod or custom environment.

The Environment choice is available before connecting and is retained while
setting up access. Choose Dev, Test, Integration test, Staging, Prod or a custom
name before adding the account to Profile. Integration test uses the existing
Test classification; Prod sets the production flag. This describes how the
Product uses the account and does not change its AWS permissions. More named
environments can share the account through Profile's **Add environment** action.

Read-only uses AWS `ReadOnlyAccess`. Deploy uses `PowerUserAccess`; IAM
administration and PassRole need separately configured permissions. An imported
role retains its existing permissions. Environment labels describe how a Product
uses an account; the AWS role policy is what limits access to resources.

The account appears as shared with the product team and agents. The product owner
can turn off agent access or disconnect it. Team members can select **Use with
AWS CLI** for a configuration snippet. For example, using fictional identifiers:

```ini
[profile example-product]
credential_process = adp aws session CONNECTION_ID --product PRODUCT_ID --project PROJECT_ID --credential-process
region = us-east-1
```

Sign in to ADP and run `aws sts get-caller-identity --profile example-product`.
Omitting `--project` uses the Product's Base project. The command supplies AWS's
credential-process JSON directly to the AWS CLI and does not persist credentials.
`adp aws list --product PRODUCT_ID --json` lists shared connections.

Sharing an existing personal connection is an explicit action in the setup view.
It invalidates the old verification and displays the replacement trust policy.
The saved setup can be resumed after closing the page. Shared sessions become
available only after the updated role passes verification.

## Authorization and revocation

- The connection has a tenant-bound Product owner in the existing vault. Generic
  user/team/organization resolution excludes this ownership scope.
- AWS trusts the existing gateway broker with an ExternalId and required tenant
  and Product session tags. Verification tests another attributed user and checks
  that incorrect or missing scope and ExternalId values are refused.
- Human sessions check current team membership and the active Product/Project
  relationship before and after STS. Platform administrator visibility alone is
  not an AWS session grant.
- Worker requests use authenticated workload authority and the immutable Project
  run record. Request-supplied Product IDs cannot select authority. Existing
  accepted execution policies, credential allowlists, operation limits and
  service delegations still apply.
- Sessions last at most 15 minutes. CloudTrail tags and the gateway audit record
  identify the user, Product, Project and, for workers, run. Removing membership,
  revoking a connection or turning off agent access prevents subsequent sessions;
  already-issued sessions expire normally.

The delivery engine continues to orchestrate work; credential authorization stays
at the broker and service adapters.

## Deployment and verification

Migration `198_product_aws_credentials` adds Product ownership without changing
existing credentials. Downgrading refuses to turn Product credentials into
organization-wide credentials. The existing frontend deployment script publishes
`aws_role_product_v1.yaml` alongside the personal and model-routing templates.

Deploy the migration/backend and frontend/template through the existing workflows.
Before enabling a live connection, apply its reviewed role setup in the selected
AWS account and verify access using a second team member and a protected agent
run. Also verify that another Product, a removed member and a revoked run cannot
receive credentials. Local tests mock STS; they do not attest a live AWS role.
