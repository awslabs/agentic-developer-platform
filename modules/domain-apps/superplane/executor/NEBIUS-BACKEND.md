# Calling the existing Nebius backend plugin

`superplane_executor.nebius_backend.NebiusBackend` wraps the existing `SkyPilot`
transport. Construct it with the selected public provider descriptor and the
original issue's asynchronous authorization callback:

```python
backend = NebiusBackend(sky, selected, authorize)
identity = await backend.identity()
result = await backend.inventory(scope, previous=retained_inventory)
# Store this public metadata in the existing operation/provider record.
retained_inventory = result["retention"]
handle = backend.hybrid_handle(scope, instance_id, "hybrid_node", "join", request_id, deadline)
# Save handle before the submission; a timeout never permits a new UUID/retry.
await backend.submit_hybrid_action(scope, instance_id, "hybrid_node", private_input,
                                   request_id=request_id, deadline=deadline)
step = await backend.hybrid_action_status(handle)
```

`selected` contains exactly `provider` (`nebius`), `credential_id`, `tenant_id`,
`project_id`, and `region`. The caller validates its Gateway owner/current-consent
metadata separately; provider identity does not invent those attestations.
`authorize` must raise when the original issue is no longer authorized. It runs
before **each** network request, including independent identity, inventory, submission and status calls. Each
method performs one request with a 20-second timeout, fitting the existing API
request budget. Inventory and the fixed queued worker authenticate their actual
provider binding; no redundant identity HTTP request extends the API call. The existing transport reads its current service
token on each call and supplies its existing origin/TLS/error boundaries.

`scope` contains the existing `org_id`, `workspace_id`, `allocation_id`,
`operation_id` and `cluster_name`. Allocation ID determines the existing capacity
name hash; operation ID independently identifies the original step. Retention
stores the selected binding, allocation scope, cloud cluster name and cumulative
exact instance/disk/GPU-cluster/security-group IDs. A subsequent cleanup operation may reuse that metadata
for the same allocation under its own current authorization; its operation ID
is checked against each new response, not substituted into the capacity name. Retention is public metadata, not a new storage service or
credential record.

Inventory accepts only complete paginated backend observations. It checks each
resource's project/name/ID, attached disk coverage and exact known-ID absence.
Keep the returned retention before teardown so a later read can observe IDs even
when SkyPilot has removed its handle. An empty instance list alone is not
cleanup proof. The interface observes instances, disks, GPU clusters and managed security groups,
including attachment coverage. Static public IP creation must remain disabled by
the launch guard; ordinary dynamic public addresses are instance-bound.

Hybrid calls permit only the two packaged script names and select their locked
digests internally. Private input stays in the authenticated request body and
then backend SSH stdin. Do not place this input in task environments, tool
history, receipts or request logs. Returned fields are restricted to the
canonical scripts' public results; joining or configuring a tunnel does not
claim successful GPU workloads or centralized logs.

Hybrid execution uses the existing SkyPilot LONG request machinery. Only public
binding and authenticated ciphertext enter its request storage; the mounted
backend credential derives the wrapping key, and the fixed worker decrypts in
memory before SSH stdin. `deadline` is a current approved UTC epoch second within
900 seconds; both worker and remote process-group timeouts enforce that window.
Status polling returns only public results from the original UUID, never client
pickle, private request bodies or worker logs. `inventory_seed(scope, cloud_name)`
constructs empty public retention for an approved deterministic cloud name before
first launch; the backend still verifies the actual provider inventory.

Calls are never retried automatically. A timeout after a hybrid action may have
applied effects; inspect that original node and operation before another step.
This client does not launch capacity, choose profiles, create activations, grant
consent, install prerequisites, or persist state itself.
