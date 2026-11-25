# One serving request across available capacity

Use this path for independent serving replicas, including "four nodes wherever
available" across AWS and Nebius, Spot and On-Demand. It does not split a batch
program into duplicate Jobs or claim distributed tensor parallelism across clouds.

The user specifies the model, useful capacity or traffic, allowed providers and
markets, retention, total cost and time constraints. The agent owns model sizing,
GPU choices, installed profile discovery and fallback. Ask only for missing
material constraints. Do not ask the user to write profiles, handoffs or API JSON.
Maintain a short task board for approval, acquired/joined capacity, working
replicas, inference and cleanup. Publish meaningful changes such as "two nodes
are serving; trying the remaining two on another allowed market", including
the actual provider/region/market selected, without losing the overall goal.

## Review one strategy

1. Read the workspace and `adp superplane deploy profiles --workspace "$WORKSPACE"
   --workload-kind serving --json`. Choose installed runtime-compatible profiles
   for the requested providers and markets. Read actual provider quota evidence
   and current workspace commitments when selecting capacity; a catalog entry or
   dry-run is not available GPU capacity. Preserve the existing credential flow.
2. Size one serving replica per requested node. Choose GPU memory for the model,
   precision, tensor parallelism and context, then allow suitable accelerator
   alternatives within the installed ceiling. A single SkyPilot cluster remains
   homogeneous. Use separate children to combine provider/market placements.
3. Write a private parent request file with `request_id`, `name`, `profile_ids`,
   `desired_nodes`, `model_options`, `max_cost_micros` and `deadline_utc`. The model
   options are the usual model name, precision, framework, replica count,
   GPUs per replica, tensor parallel size and maximum model length. For this
   path `desired_nodes` equals the replica count. The hosted CLI supplies the
   original `product_run_id`; never copy another worker's run identity.

```sh
adp superplane capacity preview --workspace "$WORKSPACE" \
  --request-file request.json --json
```

Present the returned strategy and request its existing standard operation
approval once. After approval, retain the unchanged request file and revision:

```sh
adp superplane capacity create --workspace "$WORKSPACE" \
  --request-file request.json --approval-id "$APPROVAL" \
  --plan-revision "$REVISION" --yes --json
```

The returned `capacity_request_id` is the stable parent identity. Its allowed
profiles, model, total cost and absolute deadline govern every child, including
failed attempts. The parent approval does not authorize a different model,
unlisted market/provider, extra nodes, a new deadline or unlimited retries.

## Fill remaining capacity and keep successful children

Generate an ordinary child deployment request and SkyPilot handoff for a suitable
installed profile. Give each child its own operation UUID and workload name.
Start with small children when capacity is uncertain so one unavailable placement
does not discard all acquired nodes. The API chooses and reserves disjoint
installed hybrid join slots; do not copy another child's slot, allocation ID,
operation, approval or native request. Do not hand-edit the installed roster.

```sh
adp superplane capacity allocate --workspace "$WORKSPACE" --id "$PARENT" \
  --request-file child.json --yes --json
adp superplane capacity status --workspace "$WORKSPACE" --id "$PARENT" --json
```

The child file uses the existing deployment request fields, with its concrete
profile, handoff, node count and share of the serving replicas. Omit child
`approval_id` and `plan_revision`: the API derives the exact child authorization
from the approved parent bounds. A rejected allocation is not permission to
launch directly through a different CLI or credential.

Execute each returned child through the normal `deploy execution` commands:
launch, observe, WireGuard node/gateway, join, finalize. Keep its native request
IDs, node name/UID/provider ID and cleanup actions separate. Preserve Ready
children while a remaining child tries another admitted profile. A request with
an unknown outcome occupies its capacity/budget/slot until reconciled; do not
turn a timeout into a duplicate launch. Quota, available capacity and Spot
interruptions are actual observations, not reasons to restart successful siblings.

## Apply one shared workload and prove distinct nodes

Read server-composed workloads after the admitted children have joined. This
returns original child Deployments and one stable private Service. Their model,
precision, context, runtime, authentication and destination must agree. The
known vLLM tensor-parallel argument may follow each admitted child's GPU sizing;
other runtime/security arguments remain exact. Pod anti-affinity
ensures that four replicas need four distinct nodes even if a node has many GPUs.

```sh
adp superplane capacity workload --workspace "$WORKSPACE" --id "$PARENT" \
  --json > group-workload.json
python /app/skills/skypilot/scripts/grouped_serving.py apply \
  --context "$REGISTERED_CLUSTER_CONTEXT" --manifest-file group-workload.json \
  --receipt-file group-uids.json
```

Use the existing broker-delivered registered-cluster kubeconfig. The helper
records pending create intents and observed UIDs through `capacity receipt` in
the parent API, as well as the private local receipt. No confirmed receipt means
no next create. Adding another child preserves previously created Deployments
and the Service; do not apply the per-child Services from native execution.
Never delete a successful child's Deployment merely to make a fallback fit.

Combine the original child execution `nodes` receipts into `nodes.json`, then:

```sh
python /app/skills/skypilot/scripts/grouped_serving.py status \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json \
  --manifest-file group-workload.json --nodes-file nodes.json
```

This validates Pod→ReplicaSet→original Deployment ownership and original live
Node UIDs/provider IDs. Report the actual distinct Ready node count, separately
from requested nodes and provisioned VMs. Perform an authenticated inference
through the returned shared endpoint using the ordinary serving probe; a Ready
node or created Service is not proof of inference. Keep the credential value out
of issue comments and logs. Apply only validated serving CSRs when normal logs
require them; never bypass TLS.

## Cleanup the whole request

For a finite run, reserve cleanup time inside the one parent deadline. Remove the
shared endpoint and all recorded child Deployments before native child teardown:

```sh
python /app/skills/skypilot/scripts/grouped_serving.py cleanup \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json
```

The helper sends real UID preconditions and foreground deletion. Repeat bounded
reads/cleanup of the same receipt until `objects_absent` is true; a replacement
UID is a refusal, not a target to adopt. Then run each original child's `down`
and `cleanup-node-N`, verify its nodes, provider resources, SSM registration and
WireGuard state are absent, and read the parent status. Include failed and
interrupted children. Do not clear operation records to free an occupied slot.

If the worker restarts, read the same parent's durable `workload_receipt` and
restore the local receipt with that parent's group ID, workspace, target and
fingerprint. Recheck recorded UIDs; never infer ownership from name alone. A null
UID denotes an unresolved create, requiring observation of that original intent
before any repeated create or cleanup. Preserve physical absence and native
budget/accounting settlement as separate results if the status API fails.
