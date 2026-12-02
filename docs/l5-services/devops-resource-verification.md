# Verify DevOps workload and log access

After [disabled-space setup](devops-setup-activation.md), a Product owner can
register one exact Lambda function or ECS service and CloudWatch log group in that same AWS
account and region. Verification is a separate purpose from space creation or
adoption and normal investigation consent. It does not run a task, enable native goals, open
the native UI, or change existing IAM permissions without the selected managed-reader setup.

The existing-role path requires a distinct resource role. Its trust must
allow only `aidevops.amazonaws.com`, with `aws:SourceAccount` equal to the hosting
account and `aws:SourceArn` equal to the exact
`arn:aws:aidevops:REGION:ACCOUNT:agentspace/SPACE` ARN. Its inline policies must
allow only `lambda:GetFunction` on the selected function (or `ecs:DescribeServices`
on the selected service and `ecs:DescribeClusters` on its cluster) and
`logs:FilterLogEvents` on the selected log group. Additional identity grants,
managed policies, permissions boundaries, conditions, and denied permissions
need separate review; this path does not silently widen or rewrite them.

The selected ADP setup connection is separate from that resource role. During
the retained verification operation its broker session permits exact-space
reads and AWS association creation, read-only inspection/simulation of the
selected resource role, the exact Lambda/log reads, and `iam:PassRole` for only
that role with `iam:PassedToService=aidevops.amazonaws.com`. Every provider call
rechecks the current Product owner, configuration, connection, consent, durable
work, lease owner, and fence. The verification session has no task, goal-write, deletion, unrelated
integration, or IAM-write authority.

## Select a workload and optionally let ADP create its reader

The existing configuration-options API includes `profile_targets` derived from
authorized, current Product AWS environment bindings. The UI fills the account,
Region and connection when there is one unambiguous target and labels them
"Filled from Product profile." With multiple environments, the owner selects one;
that choice fills the related account and connection together. Saved DevOps
settings are preserved. Expired or mismatched binding evidence is not suggested.

The Product UI and API use the same selection and consent flow. After creating
or linking a workspace, `GET /bindings/{binding_id}/workload-options` discovers
ECS services, Lambda functions and log groups tagged with this Product's ID in
the selected AWS account and region. Untagged resources can be entered explicitly;
all selections still require same-account identity and real provider readback.
Discovery also returns `suggested_selection` when exactly one workload and its
log group share an explicit `Workload` tag. Reading setup preselects a sole
matching workspace and this suggestion, without granting consent or starting
provider work. Ambiguous matches require selection; entered values and retained
operation receipts are preserved. Technical settings remain available under
the workload and access details.

Before an investigation, the run form shows its AWS account and Region alongside
the selected workload and logs. Multiple saved workspaces require an explicit
target selection. Investigation input currently scopes AWS resources and
telemetry; adding a repository to Product Profile alone does not include its code
in an investigation or authorize a native repository integration.

`POST /bindings/{binding_id}/resource-selection`, with the current configuration
`If-Match`, prepares the selection without any provider writes. Supply
`workload_kind` (`ecs` or `lambda`), `resource_arn`, `telemetry_arn`, and either
`manage_role: true` or an existing `role_arn`. For ECS, use the full service ARN
including the cluster and service names. The response includes the canonical
`resource_selection`; use it unchanged in the consent and check requests below.

Managed setup derives one role name from the connection, selected resources,
native space and provisioning contract. The response includes its exact trust,
read policy, required permissions-boundary ARN and scope tag for review. The
infrastructure owner installs that managed read policy. The worker requires it
as the role's permissions boundary during `CreateRole`, then attaches only that
same policy as the role's identity permissions. It cannot write inline policies,
change the boundary, edit policy versions or attach another policy. The connection
prerequisite explicitly denies those changes on the selected reader and policy.

The worker provisions the reader only under resource-verification consent, using
a separate IAM-only broker session. It checks the installed boundary document
before any role write and reconciles lost create/attach responses by reading
the same role. Conflicting trust, tags, attached policies, boundaries or inline
permissions stop setup; it never overwrites them. Ordinary verification and run
sessions receive no IAM write authority. Existing selections and their digests
remain unchanged when managed setup is absent.

The AWS connection must permit installation of that exact reader. The response's
`installation_inputs` are consumed by the separate Terraform root
`modules/L5-services/infra/devops-resource-provisioning/`, with its own private
backend. An AWS administrator reviews this connection permission prerequisite;
it creates the immutable reader policy and attaches one separate setup policy to
the connection. It does not create the workload reader,
space, association, or run. Those remain ADP API/worker operations. No connection
trust or other connection policy is changed. The created reader is retained for
the workspace; removing the prerequisite does not delete it. The required
`workload` object returned in `installation_inputs` defines the boundary's exact
reads and the connection's native DevOps association permissions. Older unbounded
managed-reader provisioning requests require a new selection and consent; setup
does not add a boundary to, or rewrite, an existing reader.

### Diagnostic access and setup Tasks

Select **Include diagnostic access** in the Investigation workload card, or
pass `diagnostic_access: true` to the resource-selection API. This adds
`lambda:GetFunctionEventInvokeConfig` on the selected Lambda (when applicable)
and `cloudtrail:LookupEvents` in the selected region. CloudTrail requires
`Resource: "*"`: its permission covers that account's regional event history.
Workload/time lookup filters do not narrow IAM authority. Other workload reads
retain their exact resource ARNs. Existing selections keep their original
permissions and fingerprints unless this option is selected.

For a disabled draft, **Set up with ADP Agent → Apply and verify workload access**
prepares `execution.mode=configure_access`, with `resource_access` containing
the selected workload/log ARNs, `manage_role: true`, diagnostic choice and an
expiry. The Codex L5 setup Task inspects code and deployment evidence, returns
typed `access_profile` (`workload` or `diagnostics`), and executes the frozen
selection through ADP's ordinary owner-consent and binding-operation APIs.
The model cannot supply arbitrary policies or expand the prepared scope.

ADP creates a new deterministic reader when permissions change. Updating an
existing association requires its exact prior association ID and role from the
retained binding; AWS drift stops the update. The original update is journaled
before submission and recovered by readback. The previous reader is retained.
ADP verifies actual function/retry configuration and bounded CloudTrail reads,
then closes that Task's setup consent. Missing asynchronous configuration is
reported as absent; access denied remains a failure. Task stages and progress
appear in the setup card. This mode starts no investigation and does not change
alarms or budgets; normal activation and run consent remain in force.

A reader inspection after successful setup follows the binding generation
created by that exact completed verification operation. ADP checks its original
owner, request, selection and native association receipt; another operation or
configuration change still stops the prepared Task. This read does not reopen
setup consent or repeat installation.

Install missing privileges from the returned `installation_inputs` using the
independent provisioning root before retrying a failed setup. A policy plan or
simulation alone is not a successful resource verification.

A completed Task whose access check failed before association submission can
be prepared again after its consent and worker operation are closed. ADP retains
the previous Task and operation, rechecks sources and issues fresh bounded
authority. Failed/refused Tasks, unfinished work and uncertain association
submissions retain their recovery gates. Blocked observations retain the selected
workload as a candidate, never as proof of verified access.

AWS contracts: [Lambda asynchronous configuration](https://docs.aws.amazon.com/lambda/latest/api/API_GetFunctionEventInvokeConfig.html),
[CloudTrail event history](https://docs.aws.amazon.com/awscloudtrail/latest/APIReference/API_LookupEvents.html),
[CloudTrail IAM scope](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscloudtrail.html),
and [association updates](https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_UpdateAssociation.html).

## Supported API sequence

Use the Product/project DevOps service prefix:
`/v1/products/{product_id}/projects/{project_id}/services/devops`.
The configuration must be a disabled investigation draft with its original
ADP-created or exactly linked customer binding, a healthy Product AWS environment,
and native prevention disabled. A separately saved SSO policy remains unchanged.

1. Revoke earlier consent if still active. `POST /delegation-scope` with the
   binding ID, `for_control: true`,
   `control_action: "devops_resource_verification"`, and `resource_selection`.
   The selection contains `account_id`, `region`, `role_arn` for the resource
   role, `setup_role_arn` for the selected connection, its pinned credential
   `connection_ref`, `workload_kind: "lambda"` or `"ecs"`, the exact `resource_arn`, and
   the exact `telemetry_arn` ending in `:*`. For ECS, `cluster_name` matches the service ARN; `namespace` is null.
2. Review the returned canonical selection and scope. `POST /delegations`
   supplies that same selection, binding, purpose, scope digest, explicit
   expiry, configuration `If-Match`, and a new `Idempotency-Key`.
3. `POST /binding-operations` supplies `action: "check"`, current
   `configuration_revision`, `binding_id`, and the reviewed canonical
   `resource_selection`, with binding `If-Match` and a new idempotency key.
   This persists normal setup intent/work before the worker contacts AWS.
4. Read the operation and binding. Failed verification retains a specific gap
   such as `resource_role_trust_outside_selected_space`,
   `resource_role_requires_inline_policy`, or `association_readback_mismatch`.
   Successful verification retains the actual association, policy snapshot,
   workload/log read observations, and a fresh disabled-goal readback.
5. `GET /bindings/{binding_id}/resources` returns content-addressed
   `resource_refs` and `telemetry_refs`. Select those exact references in the
   account environment and manual trigger. The Product environment remains an
   environment; its account/region reference is not relabeled as a workload.
6. Explicitly activate the bounded manual configuration, with no budget setup required,
   and authorize a fresh ordinary execution grant for its new revision.
   Verification consent cannot authorize that run.

A successful registration reports `native_readiness: "verifying"`. It proves
current resource selection/access, not successful investigation, diagnosis,
release verification, or native readiness. Those still require their own
bounded live acceptance evidence.

Readback references expire after 15 minutes; the provider credential expiry is
retained separately and never extended. Changes to the selected Product
environment, connection, binding, policy observation, or reference revision
invalidate admission and subsequent execution authority. To refresh after
activation, disable the configuration, clear the old workload references and
manual trigger, review fresh resource-verification consent, and check the same
space again. The original creation receipt or successful exact-space link is
retained. Adopted spaces remain customer-owned, and verification never changes
goals or adds native deletion rights. Re-select the
new references and explicitly activate/authorize the new revision.

## Recovery and fixture prerequisites

A resource check records preflight separately from association submission. A
credential, policy, workload or log-read failure before `AssociateService` can
be retried with fresh verification consent on the same workspace. Immediately
before the actual SDK call, after the current broker authority check, the worker
durably records submission. Later preflight failures cannot erase that record.
Successful checks retain the observed association, and conflicting concurrent
checks cannot both claim submission.

A lost association response records `association_outcome_unknown`. Revoke the
old verification grant and authorize the next check generation. It first
reconciles the exact association and never blindly repeats an uncertain
creation. A conflicting association or a missing uncertain result needs
operator review; the worker does not modify or delete an existing association.

For older managed-reader checks affected by the credential-identity comparison
defect, the broker can recognize one bounded preflight failure from its committed
vault audit history. It requires the original ADP-created workspace, unchanged
selection, a single failed attempt, expired leases, and exactly the six session
issuances that precede the first reader API call. Any later checks must be the
original read-only reconciliation chain. The worker retains this proof and the
old uncertainty in its new submission journal. Missing audit evidence, changed
ownership or scope, repeated attempts, a recorded write, or history older than
24 hours leaves recovery blocked. An empty AWS listing alone never permits a
retry. This compatibility path uses the existing check API and grants no extra
provider permissions.

Workload and log resources must already exist. A queue-only fixture with logging
disabled does not satisfy this prerequisite. Use a separately reviewed,
isolated investigation fixture with a precreated exact log group, minimal log
writes, deterministic synthetic failure/recovery inputs, and actual telemetry
readback. No fixture deployment or native task is implied by registration.

AWS documents the native ARN and association permissions in the
[DevOps Agent authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_devops-agent.html).


### Exact association updates and rejected-attempt evidence

AWS authorizes `UpdateAssociation` against both the parent Agent Space and its
association ARN. For a managed reader replacement, the generated session and
installer inputs include only the owner-selected association ID. The setup
policy retains the Region and AWS service-type conditions. Session policies
share equivalent Region and expiry denies to stay within STS's 2,048-character
limit; IAM reads remain global and every allow retains its exact resources.

After a denied replacement, the owner can call the existing
`POST /binding-operations/{operation_id}/reconcile` endpoint with a reason and
idempotency key. This read-only path requires the same disabled configuration,
owner, connection, binding generation and resource selection, closed verification
consent, one completed worker attempt, and an expired worker lease. It checks a
bounded CloudTrail window for exactly one matching `UpdateAssociation` rejection
and reads the exact association to confirm the prior reader remains installed.
Missing, incomplete, conflicting or successful update evidence cannot qualify.

The operation's readback gains an `association_rejection` receipt containing the
native request/event identifiers and evidence digest. Its blocked state and
original submission journal remain intact. This reconciliation does not renew
consent, dispatch setup work, or authorize another update or investigation.
