# Existing-cluster API connectivity

This independent Terraform root owns the VPC Lattice resource gateway,
TCP Kubernetes API resource, RAM share, ADP resource endpoint and scoped
security-group rules for one connection between existing clusters.

Use the [installation wrapper and guide](../../installation/cluster-connectivity/README.md)
for private inputs, existing Product AWS connections, saved plans, optional
ADP IAM role bootstrap and verification from real ADP pods.

This root uses its own state key and does not own either cluster or VPC.
The `bootstrap-adp/` root owns only an optional ADP networking setup role.
