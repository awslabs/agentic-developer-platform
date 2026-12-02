# Insights controller registration

The worker's IAM role alone does not authenticate it to the Gateway's internal
service routes. `platform/controller-registration.tf` owns its registry entry in
the existing Insights workload backend, alongside that role. The generic agent
registration API intentionally rejects reserved platform roles.

Set `ADP_INSIGHTS_CONTROLLER_TENANT_ID` in the existing AWS deployment-config
snapshot to the cell's exact tenant. The loader exports it to Terraform for the
release. Existing snapshots omit this optional setting and remain unchanged.
No tenant, Product, cell or credential value belongs in repository source.

Before initial application, use the same verified AWS account and read the
Gateway registry table parameter. Query its `by-role-arn` index for the exact
worker-reader ARN and consistently read the proposed key
`adp-<environment>-insights-controller`. Stop on a different or duplicate
registration. If an item already exists, stop and identify its current state
owner. The pinned AWS provider does not support importing this item resource;
reconcile through its original owner before planning. Do not overwrite an
existing entry or manage it from two backends.

Review a fresh plan under the backend's existing lock. Initial registration
should add one item using the current IAM role ID, with no role/trust changes,
replacements or unrelated drift. The deployment policy prerequisite adds only
the registry parameter read, table metadata reads, and item operations restricted
to this exact key. The pinned AWS provider reads the table, continuous backups,
TTL and tags; its item lifecycle uses GetItem, PutItem, UpdateItem and DeleteItem.
An authorized access owner applies that prerequisite; the
deployment identity gains no IAM mutation permissions.

After application, verify the stored role ID, tenant and two project-export
capabilities. The entry provides no raw credentials, model access, cross-tenant
capability or tenant reconciliation exports. It does not create an agent process.
Bind the separate controller using `scripts/bind_continuous_controller.py` with
the cell's current routing revision and existing operator identity. Product
policy, source authorization and service delegations remain mandatory.

Registration does not enable the controller, change replicas, accept a release,
reset a flow attempt, or provide qualification evidence. Install and verify the
reviewed workloads through the protected workflow, then run the existing
continuous preflight and real CONT-01 through CONT-06 qualification.
