# Independent job-host reconciliation

The reconciler uses the scheduled S3 entry point
`python3 scripts/reconcile_instances.py --environment dev --region <approved-region> --group-ids <approved-numeric-list>`.
It requires the dedicated `adp-dev-gitlab-runners-reconciler` GitHub environment
role, not a platform deployment role. The operator supplies the protected
account, region and approved group list. Terraform creates that role, one
non-secret String heartbeat parameter per configured group, and an exact
manager role permission to update only its own parameter. These are runner-state
resources; destroying runner state removes the parameters and role.

The guard sidecar writes its heartbeat before acknowledging a manager start.
The manager process then pulses a memory-backed file every ten seconds; the
sidecar renews its AWS heartbeat only while that file stays fresh. If AWS
renewal stops, the manager's watchdog ends the runner before the scheduled
reconciler acts. Reconciliation reads the server's parameter modification
time rather than trusting the parameter value as a timestamp. An age of more
than 120 seconds (or an inactive initial parameter) makes a group eligible.
Healthy managers and their assigned instances are left alone.

Every requested ASG must have the exact environment and group tags, and EC2
instances must match its group identity and AWS Auto Scaling owner tag.
After liveness expires, the reconciler removes ASG scale-in protection,
sets desired capacity to zero, and terminates only detached instances that
retain the verifiable owner tag. It waits up to six minutes and exits with a
failure if **any** owned active instance or ASG member remains. Missing,
ambiguous or mismatched inventories fail without attempting an unrelated
termination; operators must investigate those failures rather than relaxing
owner checks. The manager deployment and shared GitLab resources are never
deleted by this command.

With a five-minute schedule, at most 30 seconds of pulse freshness, a
120-second heartbeat window and a six-minute verification window, the
nominal bound is 13.5 minutes plus dispatch/API overhead. The workflow's
420-second timeout covers API overhead, but real schedule latency, AWS
termination and detached-tag behavior require #9291 live qualification;
this repository does not claim a live fifteen-minute measurement.

## Isolated qualification fixtures

The same schedule has a separate, optional job for one retained qualification
run. Set `GITLAB_RUNNERS_QUALIFICATION_RECONCILE_JSON` only in the protected
`adp-deploy-dev` environment after its two role policies and live ASG bindings
have been reconciled. The JSON contains `run_id`, `account_id`, `region`,
`role_arn`, `parent_group_id`, `group_ids` (two numeric strings), and `asg_arns`
(each group ID mapped to its exact current ASG ARN). Use the suffixed reconciler
role created by the independent qualification backend. Retain the complete UUID;
the shortened role suffix alone is not an ASG ownership binding.

An absent configuration skips the fixture job before AWS authentication. The
guard rejects the product groups and qualification parent, assumes only the
derived fixture role, and verifies both live ASG ARNs and ownership tags before
calling the existing bounded reconciler. The product job retains its original
role and group list. Clear the fixture configuration after verified teardown,
before removing the fixture role.

Protected manager access belongs to the original product backend's existing
EKS access association. Its optional `qualification_deployment_access` variable
contains the retained `run_id`, `parent_group_id`, and two `group_ids`. It adds
only the two manager namespaces while preserving the product namespaces.
The fixture backend cannot own or extend that association. After fixture
cleanup, set the variable back to `null` in the original backend and verify
that only the product namespace access remains. These bindings do not activate
managers or authorize full Terraform teardown.

The manual `gitlab-runners-namespace-check.yml` verifies the existing deployment
role through the same `adp-gitlab-deploy-dev` OIDC environment used by activation.
Its protected `GITLAB_QUALIFICATION_NAMESPACE_PROBE_JSON` contains
`schema_version: 1`, `account_id`, `region`, `cluster_name`, `role_arn`, `run_id`,
`parent_group_id`, `product_group_ids`, and `fixture_group_ids`. Group IDs are
numeric strings; the two fixture groups must be separate from the product and
parent. Dispatch from the exact reviewed main commit, binding the account, run
UUID and SHA-256 of sorted-key compact JSON configuration.

After the association is reconciled, this job reads each approved namespace's
runner service account and pod list, validates its IRSA role, then requires an
explicit Kubernetes Forbidden response for listing pods in `kube-system`.
Transport failures and expired authentication cannot pass that negative check.
It changes no Kubernetes resources or Terraform state, reads no token secrets,
and prints only redacted observations with identity/configuration hashes. Keep
the workflow ID and its completed source/identity/read results with the private
coordinator verification receipt before manager activation.
