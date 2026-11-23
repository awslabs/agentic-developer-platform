# Native execution prerequisites for an existing cluster

This root installs a dedicated EC2 node role/profile, a native `EC2_LINUX` EKS
access entry, and the two fixed SSM documents consumed by the maintained native
executor. It launches no instance and grants no launch authority to the Product
connection. `execution_ready` deliberately remains false.

The node role can describe only the selected cluster, pull ECR images, use EKS
Pod Identity and communicate with SSM. Set `node_cni_permissions=true` only after
checking that the cluster's `aws-node` service account uses neither IRSA nor EKS
Pod Identity. That enables the regional IPv4 VPC CNI policy on the node role.
Use a native node in the selected cluster's region/VPC; this is not hybrid-node
registration or cross-region networking.

Supply private Terraform variables for `region`, `account_id`, `cluster_name`,
`operator_profile`, `operator_role_arn`, `connection_name`, and the explicit
`node_cni_permissions` selection. The operator assumes the existing target-account
installation role; it is separate from the Product connection and the node role.
Supply the existing protected S3 backend with an account-owned stable state key,
`allowed_account_ids`, encryption and S3 lock files. Verify bucket ownership before
initialization. Keep inputs, plans, Terraform data and outputs outside Git.

```sh
export TF_DATA_DIR=/private/node-setup/terraform-data
terraform init -input=false -backend-config=/private/node-setup/backend.json
terraform plan -input=false -var-file=/private/node-setup/inputs.tfvars.json \
  -out=/private/node-setup/reviewed.tfplan
# Review every resource, policy and target; refuse unplanned updates/deletions.
terraform apply -input=false /private/node-setup/reviewed.tfplan
terraform output -json > /private/node-setup/outputs.json
terraform plan -input=false -var-file=/private/node-setup/inputs.tfvars.json
```

The SSM names are account/regional singletons. One retained state must own them;
do not instantiate another independent copy or import another installer's objects.
Extending this setup to another cluster must preserve this ownership. Existing
unmanaged roles, entries or documents must be reviewed rather than overwritten.

Before authorizing execution, obtain the prepared AMI and its measured runtime
manifest described in [the native transport contract](../../../executor/node-command/README.md).
Use those exact inputs to scope the Product role's launch/pass-role/command and
cleanup permissions and to validate its registered execution profile. Ordinary
GPU AMIs do not contain the required launchers or measured runtime. Installing
these prerequisites does not establish a valid execution profile, registration,
Spot availability, node joining or workload success.

## Optional existing hybrid-node path

Set `hybrid_execution` to the existing Product role name, registered workspace
UUID, hybrid node-role ARN, its exact EKS access-entry ARN, and the existing
WireGuard gateway instance ID. Reuse this root's original backend and retain all
existing native/Spot inputs. Review a plan adding only
the `adp-superplane-<connection>-hybrid-execution` managed policy and its
attachment to the Product role. A managed policy avoids the role's fixed inline
policy size limit. The module does not
change role trust, create another node role, register another access entry, or
create a gateway.

The policy grants the selected node role's SSM PassRole, current identity reads,
workspace-tagged activation creation and managed-node deregistration, and Run
Command only on the selected gateway using `AWS-RunShellScript`. The maintained
execution path supplies the fixed reviewed gateway script and checks its exact
host, ENI and peer before use. This permission does not itself constrain shell
content. Kubernetes execution/CSR permissions remain a separate opt-in profile.

AWS requires `ssm:AddTagsToResource` for activation creation with tags. Tagging
is limited to the operation's five tag keys, the selected workspace, and cannot
replace another workspace's ownership tag. AWS `DeleteActivation` supports no
resource ARN or tag condition: its IAM grant is region-wide, and the execution
path must verify the exact activation against its original operation before
deletion. This is an explicit IAM limitation, not a claim of per-activation IAM
isolation. See the [Systems Manager authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awssystemsmanager.html).

Gateway IP allocation, hybrid-node image setup and actual provisioning are
separate prerequisites. Policy simulation is not a completed live join test.

When the existing gateway ENI is full but its instance has a free interface slot,
`hybrid_gateway_interface` optionally creates one additional interface and attaches
it at device index 1. Set the original `source_eni_id` and two explicit `addresses`.
First verify the instance's network limits, unused device index and address
availability. The new interface reuses the original subnet and security groups
with source/destination checking disabled; the module owns only the new interface
and attachment. Review exactly two additions with no changes to the gateway,
original interface, existing peers or IAM grants. The output supplies the new
interface ID and MAC for the installed hybrid profile. Keep this connection-level
interface after individual test runs; per-run cleanup removes its own tunnel peers
and rules. No new public IP or gateway instance is provisioned.

## Optional hybrid API return routes

A hybrid Pod can reach the private EKS API through WireGuard while the API's
reply follows an older gateway. Inspect the real source address, gateway egress
interface/NAT rules and API subnet route tables before selecting a repair.
Successful node registration through the public API does not test this path.

`hybrid_api_return_routes` adds only explicit reserved tunnel `/32` destinations
to the existing API subnet route tables. Supply `gateway_eni_id`,
`route_table_ids` and `tunnel_cidrs` in the existing private inputs; the gateway
must match `hybrid_execution`, belong to the cluster VPC and already have
source/destination checking disabled. Shared tunnel prefixes, other peers,
security groups and host NAT rules retain their owners. No runtime role gains
route-write permissions. These connection-level routes outlive individual
allocations, so reserve the selected addresses for this gateway.

Use this root's original backend and retain every existing input. Save the plan
normally, then run the read-only checker from the initialized Terraform directory:

```sh
python3 /path/to/execution-prerequisites/check_hybrid_api_routes.py \
  --inputs /private/node-setup/inputs.tfvars.json \
  --plan /private/node-setup/reviewed.tfplan
```

It verifies the exact effective API subnet tables (including main-table fallback),
the live gateway attachment, the saved plan inputs and every proposed effect.
Only selected route additions and retained no-ops pass. An existing exact `/32`
outside this state is refused even when it already points to the selected ENI;
do not import or overwrite another owner's route automatically. Existing state
drift, route replacement and unrelated changes require separate review. The only
accepted computed drift is the additional gateway ENI reporting the exact
attachment already owned by this state's unchanged separate attachment resource.

Review the actual saved plan and rerun the checker immediately before applying
that same plan through the authorized installation path. Afterward, replan and
check the resulting no-op plan. There is no atomic lock against another AWS
operator changing a route; coordinate ownership and retain native Terraform
locking. This checker never applies a plan or supplies deployment approval.

Route installation alone does not establish Pod connectivity. Verify an ordinary
remote Pod's private API TLS, ClusterFirst DNS and external HTTPS paths, then
retain its identity and real results. Keep DNS service capacity independent from
transient GPU allocation; a host-only probe cannot prove Pod DNS or Cilium.
