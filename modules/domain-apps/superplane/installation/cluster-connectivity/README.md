# Connect an existing cluster through VPC Lattice

This operator-run entrypoint creates private **Kubernetes API** connectivity from
an existing ADP VPC to an existing Superplane EKS VPC. Both clusters must be in
the same commercial AWS region. It creates no cluster, GPU node, WireGuard
tunnel, Kubernetes grant, workload or workspace registration.

The target resource gateway resolves the EKS hostname inside its VPC and forwards
TCP 443. A Resource VPC endpoint in ADP uses that exact hostname as its selected
private DNS domain. TLS terminates at EKS using the EKS certificate authority.
The hostname is not replaced by a Lattice hostname or a list of fixed EKS IPs.
VPC CIDR overlap does not require route changes for this resource access path.

Source is owned by Superplane:

- `../../infra/cluster-connectivity/`: Terraform, including optional ADP role bootstrap.
- This directory: discovery, saved-plan wrapper and in-pod verification.

## Credentials and existing AWS connections

Use an existing **Product AWS connection** for the target account. The wrapper
creates a private AWS profile whose `credential_process` invokes the existing
`adp aws session CONNECTION --product PRODUCT --credential-process` command.
Gateway still enforces Product membership, consent and the connection's trust
policy. Temporary keys are consumed by the AWS SDK, never written by this wrapper.
The operator must be signed in to the ADP CLI. Alternatively specify `target.profile`
and omit the connection/product/project fields.

In the Product AWS connection setup, choose **Purpose → Superplane — existing
cluster**. Enter the target account, region, EKS cluster name, VPC ID, cluster
security group ID and networking connection name. Use the cluster security group
reported by EKS, not a worker-node or ADP security group. The connection name must
match `name` in this wrapper's configuration and be unique to this cluster pair.

The target account owner can launch CloudFormation in AWS Console or download the
same template, parameters and instructions. The template is owned here at
`../../infra/cluster-connectivity/aws_role_superplane_v1.yaml`; Gateway publishes
it through its existing template publisher. It creates a Product/tenant-scoped
role with an ExternalId, exact EKS DescribeCluster permission, and scoped network
setup permissions. It grants no PowerUserAccess, GPU provisioning, IAM
administration or Kubernetes access. General AWS connection behavior is unchanged.

ADP stores the purpose and target in the existing connection's scopes and the
role/ExternalId in its existing secret. Resume and download use those saved values.
Verification checks trust plus EKS identity, region, VPC, cluster security group,
ACTIVE status and private endpoint configuration using the assumed role. Success
is AWS connection verification, not network or Kubernetes readiness. The existing
Product session API/CLI then provides temporary credentials; no new credential
endpoint or database table is required. Put the returned connection ID and Product
ID in `target.connection_id` and `target.product_id` in the wrapper config.

The role restricts Lattice gateways to the selected VPC, resource management by
connection tags, and RAM principals to the ADP Gateway account. Network discovery
reads are regional. The role can change ingress on the selected cluster security
group; the saved Terraform plan constrains this workflow to the TCP 443 rule.
IAM does not independently restrict that grant to one port or rule. Creation-time
tag permissions allow tagging new resources; existing resources belonging to a
different connection cannot be retagged. The template creates only the IAM role;
network resources remain owned by the separately applied Terraform state.

The target setup identity needs EKS discovery, VPC/subnet/security-group reads,
Lattice resource gateway/configuration management, AWS RAM sharing, creation of
the gateway security group, and management of the single TCP 443 ingress rule
on the selected cluster security group. Resource tags and the saved plan identify
this connection's resources. Existing service-linked roles and permission to use
Lattice must be established by the account owner. The ADP setup identity needs
endpoint/security-group management and RAM acceptance where applicable.

ADP runtime Kubernetes access remains separate. The probe uses the **existing
caller pod's AWS identity**, optionally assuming `--runtime-role-arn`. It never
injects the operator's Product session into a pod. Provision the required EKS
access entry/RBAC through the existing authorization flow before expecting the
authenticated probe to pass.

## Run

Requirements: Python 3.10+, AWS CLI v2, Terraform 1.10+, and ADP CLI for a saved
connection. Provider version 6.73 is locked because private resource DNS options
and in-VPC resource gateway DNS resolution are required.

Copy `config.example.json` to an access-controlled directory **outside the Git
checkout**. Replace all illustrative values. Keep the same configuration and
working directory for retries. Explicit `adp.subnet_ids` and `target.subnet_ids`
are optional; otherwise discovery selects one available subnet per AZ in each
cluster VPC with no automatic public-IP assignment and at least 16 free IPs.
Check that those subnets support the service in your region. Actual API/worker
source security groups must be supplied; cluster membership is not proof that
a particular pod uses a particular security group.

From this directory, using private paths of your choice:

```sh
python3 connect.py discover --config /private/link.json --work-dir /private/link-work
python3 connect.py plan --config /private/link.json --work-dir /private/link-work
python3 connect.py apply --config /private/link.json --work-dir /private/link-work --yes
```

`discover` reads AWS only. `plan` initializes the configured backend and saves a
reviewable Terraform plan. `apply` accepts only that saved plan with unchanged
configuration and staged source. Replacement/deletion plans are refused by the
wrapper. Repeated plans use the same state and resources; verify a no-change plan
after the initial apply. The wrapper never imports or takes ownership of a VPC,
cluster, source security group or existing endpoint. The one added target ingress
rule is managed independently. Existing restrictive caller egress, NetworkPolicy,
NACLs or DNS forwarding may still require owner changes.

State uses your **existing** protected S3 bucket, encrypted writes, expected-owner
validation and S3 state-file locking. The key contains a stable hash of both cluster
ARNs, with separate `connection.tfstate` and `bootstrap.tfstate` objects. Configure
bucket versioning, access control and retention in its existing owner stack. The
backend operator profile must have state and lock-object permissions (and KMS
permissions if required). Local files are private; do not attach plans or outputs
to public issues. Do not change the backend prefix between runs.

Outside an AWS Organization, leave `accept_ram_invitation=true`. For organization
sharing already enabled by its owner, set it to false; the module then expects
automatic sharing, not an invitation. Same-account connections do not create a share.

## Optional ADP setup role

An existing privileged ADP operator may create the consumer-side role:

1. Add `adp.operator_principal_arn`, the exact existing ADP IAM operator **role**.
2. Run `bootstrap-plan`, review, then `bootstrap-apply --yes` with the same config
   and work-dir arguments.
3. Read the private `bootstrap/outputs.json`; put its `role_arn.value` into
   `adp.role_arn`. Run the normal connection plan/apply.

The bootstrap creates a tagged role and inline policy. It does not grant itself
IAM administration, create a target role, or change the operator's policies. The
operator must already be allowed to create/pass the intended policies and assume
the resulting role. This role is platform setup infrastructure, not the Product
runtime connection. Its IAM policy still requires live qualification with the
selected AWS environment; SCPs/boundaries and service-linked-role prerequisites
can independently refuse access.

## Verify from actual callers

The named ADP pod must already contain Python, boto3, and (for optional exec)
kubectl. The local operator needs permission to exec into this exact pod. Choose
the API/registration pod first, then run again from an actual execution worker.
The wrapper verifies that the selected kubeconfig context points to the discovered
ADP cluster. It sends probe code and public cluster metadata, never operator keys.

```sh
python3 connect.py verify --config /private/link.json --work-dir /private/link-work \
  --context example-management --namespace superplane --pod example-api \
  --target-namespace example-workspace
```

The probe checks DNS against the exact Resource endpoint ENI addresses, TLS with
the original EKS hostname/CA, runtime AWS authentication, and a Kubernetes pod
list in the selected namespace. HTTP reads connect directly to those verified
endpoint IPs, preventing a public-endpoint fallback. The result names the failed
stage and exception class without exposing keys or response content.

For an **existing** GPU node and a disposable, running workload on that node,
add `--node example-gpu-node --target-pod example-probe --target-container probe`.
This additionally checks Ready/NVIDIA GPU capacity, exact pod placement, log
retrieval and `kubectl exec -- true`. The target container must have `true`.
Kubectl uses the original hostname; keep private DNS stable during the check.
No pod is created. Missing permissions/tooling fail verification rather than skip.
These checks exercise Kubernetes API-mediated node access; they do not prove
WireGuard specifically, long-running watches, inference, or central log forwarding.

### Configure Kubernetes registration access

Registration signs its EKS request with the **Product connection role** obtained
from Gateway. A 401 from the pod-identity probe above does not establish that the
Product role works: these are different identities. Use `access.py` to configure
and test the Product identity. Do not give the API pod a standing administrator
grant to make that diagnostic pass.

Copy `access.example.json` to the private connection directory. Set the exact
Product role ARN, a dedicated application namespace, an existing target-account
operator profile, and whether this script may create the namespace if absent.
The script confirms the live Product session's role ID against IAM; it never
substitutes the operator identity for the Product connection. For a local profile
that assumes a target role, an optional `operator_role_arn` is supported.

If Kubernetes administration uses a different existing identity, set
`kubernetes_operator_profile` to its AWS CLI profile. This profile signs only the
operator's Kubernetes requests, without assuming `operator_role_arn`. AWS
discovery and Terraform still use the target-account operator settings, and
verification still uses the Product connection. This supports an existing EKS
access entry for an operator from another account; it creates no administrator
grant. Changing either profile requires a fresh plan.

The operator needs AWS permission to manage this access entry **and existing
Kubernetes administrator access** to install the namespace/RBAC definitions.
Its machine needs TCP 443 connectivity to the private target endpoint; when using
the Lattice path, include its security group in the reviewed connection inputs.
The script does not bootstrap administrator privileges, change cluster
authentication mode or weaken network policy. An IAM administrator is not
automatically a Kubernetes administrator.

```sh
python3 access.py plan --config /private/link.json \
  --access-config /private/access.json --work-dir /private/link-work
# Review access/reviewed.tfplan and access/rbac.json under link-work.
python3 access.py apply --config /private/link.json \
  --access-config /private/access.json --work-dir /private/link-work --yes
python3 access.py verify --config /private/link.json \
  --access-config /private/access.json --work-dir /private/link-work
```

The AWS entry is owned by `../../infra/cluster-connectivity/access/` in a separate
stable S3 state key per cluster/role. Existing entries outside that state are
refused, not silently imported. An entry is mapped to a dedicated Kubernetes
group, with **no EKS administrator policy**. Kubernetes definitions grant only:

- `get` on the exact namespace object;
- `get/list/watch` on pods and `get` on pod logs within that namespace.

No secrets, pod exec, workload writes, node changes, RBAC writes or other
namespace access are granted. Runtime execution authority remains with the
existing recorded operation mechanism; this setup does not enable GPU
provisioning or claim registration readiness beyond Kubernetes access.

Existing namespaces are never adopted or rewritten. RBAC objects use distinct
names per namespace, so the same Product role can be reused without replacing a
previous namespace's grant. Foreign RBAC objects and Terraform updates/deletions
are refused. Repeated plan/apply uses the same entry and objects. If Kubernetes
apply fails after the AWS entry is created, retain state and rerun the same
plan/apply; never create a duplicate entry. IAM propagation may require retrying
verification after a successful apply.

`verify` gets a fresh Product session through the existing credential process,
checks the namespace and pod listing, and checks denials for secret reads,
workload/RBAC creation, namespace listing and system-namespace pods. Temporary
AWS keys and Kubernetes tokens are not saved in the generated kubeconfigs.

Only after the required connectivity and access verification should the existing registration API/CLI be called.
This script does not mark a workspace ready or claim full deployment acceptance.

## Cleanup

Connections may be shared by workspaces. Workspace deletion must not destroy
them. A network owner can review a Terraform destroy plan in the private staged
`connection/` directory, and separately in `bootstrap/` after the connection no
longer needs its role. Preserve the state until removal is verified. Replacements,
imports and teardown intentionally use Terraform's explicit operator workflow.

## Validation scope

Offline checks cover Terraform schemas/mock plans, wrapper failure boundaries,
CloudFormation schema/policy assertions, Product setup/verification/session routes,
and the purpose/resume/download UI. Setup verification intentionally makes no
network writes; write permissions still need qualification in the target account.
They do not establish that a live Lattice/EKS connection has been deployed. The
first deployment must qualify account permissions, RAM/DNS readiness, both caller
pods and repeated no-change planning before this is treated as a proven recipe.

## Gateway API return-path diagnostic

`probe_hybrid_api_return.py` tests private EKS API replies using an explicitly
reserved tunnel `/32` on the existing WireGuard gateway. Use it only after the
original allocation is closed and that address has no live peer or other owner.
The installation operator reviews the helper and inputs before running it on
the selected gateway; it requires root for the temporary loopback address.

Supply a private JSON file with `account_id`, `region`, `gateway_instance_id`,
`gateway_eni_id`, `gateway_mac`, `source_cidr`, `api_hostname`,
`api_backend_ips` and `api_ca_pem`. Read the gateway identity/interface and
current private API backend addresses from AWS, and use the actual EKS hostname
and certificate authority. No authentication token or AWS credentials belong in
this file. Invoke `python3 probe_hybrid_api_return.py --input /private/probe.json`
on that gateway through the existing authorized installation path.

The helper checks instance/ENI identity using IMDSv2 identity metadata, refuses
existing interface addresses or any overlapping WireGuard peer, and adds only
the selected loopback alias. Each backend receives a TLS-verified `/version`
request from that source with a five-second total deadline. HTTP 200, 401 or 403
proves transport reachability without credentials. The result lists every
backend; exit code 1 means at least one failed. Normal cleanup deletes only the
created alias and independently verifies absence, including after failed TLS.

No route, peer, NAT or security-group changes occur. If the address-add command
times out and the alias exists, ownership is uncertain: the helper refuses
success and requires the operator to verify/remove that exact alias before
proceeding. Independently verify absence after any interrupted execution; a
process killed without cleanup cannot certify its own restoration.

This diagnostic proves only the gateway's tunnel-source API return path. It
does not prove ordinary Pod networking, ClusterFirst DNS, GPU scheduling or model
inference. Those require a subsequent real workload on the selected remote node.

References: [Lattice resource configurations](https://docs.aws.amazon.com/vpc-lattice/latest/ug/resource-configuration.html),
[resource endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/privatelink-access-resources.html).

### Optional registered batch execution access

Registration's observation grant remains read-only. To enable batch execution,
render and review the separate app-owned RBAC using the Product role's existing
EKS registration group, then apply it with the target cluster operator:

```bash
python execution_rbac.py --namespace models \
  --group adp-superplane-registration-00000000000000000000 > batch-access.json
kubectl --kubeconfig "$TARGET_OWNER_KUBECONFIG" diff -f batch-access.json
kubectl --kubeconfig "$TARGET_OWNER_KUBECONFIG" apply -f batch-access.json
```

This permits Jobs in the selected namespace and their Pod/log reads. Node
inventory, cordon and removal require cluster-scoped node permissions; the
executor independently fences changes by the recorded node UID and resource
version. Cleanup lists Pods across namespaces to refuse removal of nodes holding
unrelated workloads, and reads system DaemonSet ownership. Kubernetes RBAC cannot
limit these node permissions by labels. No Secret, RBAC, Pod exec or system
workload mutation permission is included. This does not grant serving-workload
access or create the AWS role/access entry. Verify the selected cluster and
namespace identities against the registration before applying.

For serving workloads, add `--serving-auth-secret model-auth` to the same
renderer command, with the actual existing workspace authentication Secret.
This adds a separate namespace Role/RoleBinding for Deployments, Services,
ReplicaSet/backend observation, authenticated Service proxy calls and reading
only that named Secret. Existing batch/hybrid objects keep their identities and
rules. It creates no Secret and grants no Secret mutation, other namespace
access or RBAC administration. Select `--profile hybrid` as well when the
workspace uses hybrid nodes. Apply once as an installation prerequisite and
verify access with the connected Product role before allocating capacity.

For the stock EKS NVIDIA AMI and the qualified `g4dn.xlarge` profile, the optional
`k8s/registered-gpu-device-plugin.yaml` supplies GPU device discovery. This optional
target prerequisite is separate from the management-cluster rollout manifests. Apply
it to the target cluster with the existing owner. Its DaemonSet selects only
Linux/amd64 `g4dn.xlarge` nodes carrying `superplane.ai/capacity`; it leaves
HyperPod's existing device plugin unchanged. It needs no Kubernetes API token.
A zero-node DaemonSet is only installed configuration: verify its Pod's actual
owner UID, Ready status, and the node's `nvidia.com/gpu` allocation after launch.

### Optional hybrid execution access

For the hybrid join path, select `--profile hybrid` on the same renderer. This
adds `create pods/exec` only in the selected workspace namespace and cluster-wide
CSR `get/list` for discovery. Existing Node and Pod inventory permissions cover
placement and cleanup checks. CNI and GPU device-plugin installation remain
separate target-owner prerequisites; this profile cannot install or modify them.

Nodeadm assigns unpredictable CSR names after joining. The hybrid profile grants
approval-subresource `update/patch` and signer `approve` only for
`kubernetes.io/kubelet-serving`, so repeated executions do not require a new
operator grant for every CSR. `--csr-name` remains available to restrict an
installation to explicitly listed requests. The profile does not itself approve
requests. Kubernetes RBAC cannot express node ownership or SAN restrictions;
the original execution agent must use the packaged `approve_serving_csr.py`
validator before approving one exact request.

The helper verifies the original SSM node name, Kubernetes UID, provider ID and
advertised IP against the live Node; the CSR's authenticated username/groups,
serving signer, usages and undecided state; and its X509 signature, exact subject
and restricted SANs. It rechecks the Node and updates the approval subresource
with the original CSR UID and resourceVersion. It never approves a client
certificate or a batch of pending requests. See the packaged
[execution sequence](../../agent/skills/skypilot/references/nebius-issue-execution.md)
for its evidence format and invocation.

The renderer uses the same Role/ClusterRole names for all profiles. Reapplying
the default batch profile removes hybrid exec and all CSR grants. Independently
installed RBAC grants remain additive and require their own review. Source
permissions are not evidence of a successful node join or logs/exec connection.
