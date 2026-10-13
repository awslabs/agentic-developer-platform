# Tools bootstrap and release state

The platform state owner, not the push-triggered tools release role, owns this
root. It defines the IAM roles and policies, encryption keys, repository,
execution table, façade build project and its log group. The release root in
`../infra` defines only the AgentCore gateway, targets and resource policy. Its
role and key inputs must come from approved bootstrap outputs in protected
configuration; the checked-in examples are not release credentials.

Do not apply either root against an old combined state. Before enabling the
release workflow, the state owner must approve and rehearse a migration against
private state snapshots at a reviewed revision. The existing state and live
resources have not been verified by this source change.

1. Disable all tools apply/dispatch paths for a maintenance window. Confirm the
   actual account, selected roles, remote state location, serial/lineage and
   live resource inventory under approved authority. If a foundation resource
   does not exist, create it through the reviewed bootstrap process, not the
   routine release role. Determine the gateway ARN before planning the façade
   IAM policy. Do not apply the old combined root with the narrowed release role.
2. Back up the combined state in the private operator store. Establish separate
   bootstrap state at `tools/bootstrap/dev.tfstate` and keep the release state at
   `tools/platform/dev.tfstate`. Using reviewed Terraform `state mv -state`
   and `-state-out` operations **on private local copies**, move *every* IAM,
   KMS, ECR, DynamoDB, CodeBuild and CloudWatch resource instance to bootstrap
   at its unchanged address. Keep only AgentCore gateway, targets and resource
   policy instances in release. Preserve instance indexes, lineage and backups;
   never use `state rm` to hide an unmanaged resource or let two roots manage it.
3. With exclusive state authority still held, review each resulting `state list`
   against its root's resource inventory, then publish the two states through
   the approved locked state procedure. Review **both** root plans with exact
   private input references. A plan that creates, destroys or updates an
   unapproved foundation resource is a stop, not an invitation to grant IAM.
   The release script rejects any non-AgentCore or destructive change.
4. Supply bootstrap outputs for `gateway_role_arn`, `gateway_kms_key_arn` and
   `assertion_signing_key_arn` through the protected tools configuration. Match
   the selected gateway ARN in bootstrap's `gateway_arn` input. Under platform
   state owner authority apply the dedicated `tools-release-rbac.tf` Role and
   RoleBinding, verify the access entry's exact group, and pre-create only the
   named Deployment, Service, two ServiceAccounts and suspended reconciler
   CronJob through the approved bootstrap process. The release Role has no
   `create` permission; missing objects must stop release, not expand access.
   The registered gateway and target ARN inputs must come from approved private
   outputs, not an invented wildcard or source-controlled environment identity.
5. An opt-in managed interceptor grants the gateway role invoke permission
   only on a future `:live` alias, without creating that alias or attaching it
   to a gateway. After real code publication and hash/alias readback, the state
   owner reviews a separate bootstrap plan supplying the same managed alias and
   bootstrap-owned interceptor execution role as inputs so the selected shared
   target Lambda receives key verification permission. Do not grant it through
   the release role. Confirm the deployed interceptor is a verified numbered
   real version before enabling protected targets. Only after the platform owner signs off both
   state plans, RBAC and protected environment may the release workflow use the
   release state. Preserve snapshots and prior receipts for rollback; do not
   destroy keys, state or other workloads to recover.
