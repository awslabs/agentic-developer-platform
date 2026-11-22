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

Only after verification should the existing registration API/CLI be called.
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

References: [Lattice resource configurations](https://docs.aws.amazon.com/vpc-lattice/latest/ug/resource-configuration.html),
[resource endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/privatelink-access-resources.html).
