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
