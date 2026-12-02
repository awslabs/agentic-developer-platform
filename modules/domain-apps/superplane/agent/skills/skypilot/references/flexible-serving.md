# One serving request across available capacity

Use this path for independent serving replicas across allowed providers and
markets, including AWS and Nebius, Spot and On-Demand. It does not split a batch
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
   dry-run is not available GPU capacity. For AWS, run the main skill's
   `aws_capacity_check.py` before the parent preview: check each independent
   child's candidate size, and combined demand for children sharing a region.
   Read each selected provider's execution
   reference: [AWS](aws-hybrid-issue-execution.md) or [Nebius](nebius-issue-execution.md).
   Follow [registered access and node preparation](node-preparation.md) before any
   child launch; use the namespace credential for management workspaces and the
   existing brokered credential for dedicated clusters.
   When AWS is allowed without a hard region restriction, try an eligible
   `placement: native-aws-v1` profile before AWS regional alternatives, matching
   the requested purchase preference. Let SkyPilot discover regions. This does
   not require a particular provider split or prevent parallel Nebius children.
2. Size replicas from the workload's GPU memory, precision, tensor parallelism
   and context. Multiple replicas may share a node when its GPUs, CPU and memory
   fit their requests. Allow suitable accelerator alternatives within the installed
   ceiling. A single SkyPilot cluster remains homogeneous. Use separate children
   to mix node sizes and provider/market placements based on availability. Check
   that every fallback offered to a child can fit that child's replica count.
3. Write a private parent request file with `request_id`, `name`, `profile_ids`,
   `desired_nodes`, `model_options`, `max_cost_micros` and `deadline_utc`. The model
   options are the usual model name, precision, framework, replica count,
   GPUs per replica, tensor parallel size and maximum model length. For this
   path `desired_nodes` is the node ceiling, independent of replica count. The hosted CLI supplies the
   original `product_run_id`; never copy another worker's run identity.
   This parent request needs no SkyPilot task, handoff or `capacity_task.py` run.
   Construct those only for an individual child after parent approval.

```sh
adp superplane capacity preview --workspace "$WORKSPACE" \
  --request-file request.json --json
```

Post the returned strategy and request its existing standard operation approval
once. Keep the original worker alive while that decision is pending; use the
bounded foreground polling in the main skill, not a final answer or a detached
wakeup. After approval, retain the unchanged request file and revision:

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
Build each handoff from that selected profile's returned `cpus`, `memory_gb`
and `disk_size`: pass them as `capacity_task.py --cpus`, `--memory-gb` and
`--disk-gb`. CPU and memory become `"<value>+"` in SkyPilot resources.
`--gpu TYPE:COUNT` specifies GPUs per node, while `--nodes` is the child's node
count. For two one-GPU replicas use `--gpu TYPE:1 --nodes 2`. Supply this model's
actual assumptions, with GPU-memory keys matching the chosen accelerator names;
do not use the bundled 70B example as the default sizing file.
Do not carry host settings over from a different profile or confuse host RAM
with the model's GPU-memory estimate. If a profile does not meet the workload's
actual host requirements, choose a suitable profile; do not lower the requirements.
Start with small children when capacity is uncertain so one unavailable placement
does not discard all acquired nodes. The API chooses and reserves disjoint
installed hybrid join slots; do not copy another child's slot, allocation ID,
operation, approval or native request. Do not hand-edit the installed roster.

Use the maintained deployment flags so the CLI constructs the flat child request:

```sh
adp superplane capacity allocate --workspace "$WORKSPACE" --id "$PARENT" \
  --operation-id "$OPERATION" --name "$CHILD_NAME" --model "$MODEL" \
  --profile-id "$PROFILE" --handoff-file child-handoff.json \
  --execution-mode issue-agent --precision "$PRECISION" \
  --replicas "$REPLICAS" --gpu-per-replica "$GPUS" \
  --tensor-parallel-size "$TP" --max-model-len "$CONTEXT" --yes --json
adp superplane capacity status --workspace "$WORKSPACE" --id "$PARENT" --json
```

Use the approved model settings and each child's replica/GPU sizing. The handoff
supplies its node count and planning; there is no child `--node-count` flag.
Omit child approval/revision: the API derives that authorization from the parent.
For an existing file, `--request-file child.json` is an exclusive alternative to
these builder flags; it must be a flat deployment request with `planning`, not
parent-shaped JSON. A CLI dry-run checks local shape only; it does not establish
server admission. Inspect the actual server reason on a refusal. A rejected child
is not permission to launch through another CLI or credential.
For a host-setting mismatch, correct the unsubmitted handoff against discovery
and retry normal validation before treating native placement as unavailable.
This is request construction, not an AWS capacity failure or a missing approval.

Keep each returned child's deployment, operation, provider request and original
node identities together. Interleave their progress: poll all admitted children,
then advance each available next action. Within a node the order remains launch
observed, WireGuard node observed, gateway observed, join observed, finalize.
After submitting finalize, follow the execution's `management_namespace` flag.
For management namespaces, continue execution GETs: the API applies the capacity
label and approves validated serving CSRs. Do not run `prepare_nodes.py`.
For dedicated clusters, GET until the original node receipt appears and run
`prepare_nodes.py prepare --apply` through the registered broker as described in
[node preparation](node-preparation.md). Its capacity label enables the GPU plugin.
Continue GET until finalization is observed. Native `SUCCEEDED` alone is
not enough. Do not wait for one child to finish its whole workload before
advancing already provisioned siblings.

Preserve Ready children while a remaining child tries another admitted profile.
An unknown outcome occupies its capacity/budget/slot until reconciled; never
turn a timeout into another launch. Quota failures and Spot interruptions are
actual observations, not reasons to restart successful siblings.

## Apply one shared workload and verify replica placement

Read server-composed workloads as soon as the first original child node is usable.
Start its independent replicas while other children finish joining; refresh and
reapply the group as new children are admitted. This
returns original child Deployments and one stable private Service. Their model,
precision, context, runtime, authentication and destination must agree. The
known vLLM tensor-parallel argument may follow each admitted child's GPU sizing;
other runtime/security arguments remain exact. Each Deployment retains its own
allocation's node selector and per-replica resource requests. Kubernetes may pack
replicas onto a larger node; verify all replicas are ready and record their actual
nodes and GPU allocations.

```sh
adp superplane capacity workload --workspace "$WORKSPACE" --id "$PARENT" \
  --json > group-workload.json
```

Set `REGISTERED_CLUSTER_CONTEXT` to the returned target's exact `cluster_arn`.
For a management namespace, export and select a fresh private namespace kubeconfig
as described in [node preparation](node-preparation.md), then apply directly:

```sh
python /app/skills/skypilot/scripts/grouped_serving.py apply \
  --context "$REGISTERED_CLUSTER_CONTEXT" --manifest-file group-workload.json \
  --receipt-file group-uids.json
```

For a dedicated cluster, use its existing broker-delivered kubeconfig:

```sh
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/grouped_serving.py apply \
  --context "$REGISTERED_CLUSTER_CONTEXT" --manifest-file group-workload.json \
  --receipt-file group-uids.json
```

Both paths use the same helper, which records pending create intents and observed
UIDs through `capacity receipt` in
the parent API, as well as the private local receipt. No confirmed receipt means
no next create. Adding another child preserves previously created Deployments
and the Service; do not apply the per-child Services from native execution.
Never delete a successful child's Deployment merely to make a fallback fit.

Combine the original child execution `nodes` receipts into `nodes.json`.
For management namespaces, refresh the namespace kubeconfig before status and
repeat `--execution-file` for every original child represented in the group.
For example, a group with two children uses:

```sh
python /app/skills/skypilot/scripts/grouped_serving.py status \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json \
  --manifest-file group-workload.json --nodes-file nodes.json \
  --execution-file child-1-execution.json --execution-file child-2-execution.json
```

Use the actual saved child responses and actual child count; this is not a fixed
two-child requirement. The helper uses each original execution API for current
Node observations because the namespace token cannot read cluster-wide Nodes.
For dedicated clusters, retain the brokered status command:

```sh
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/grouped_serving.py status \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json \
  --manifest-file group-workload.json --nodes-file nodes.json
```

This validates Pod→ReplicaSet→original Deployment ownership and original live
Node UIDs/provider IDs. Report the actual distinct Ready node count, separately
from requested nodes and provisioned VMs. Perform an authenticated inference
through the returned shared endpoint using the ordinary serving probe; a Ready
node or created Service is not proof of inference. Keep the credential value out
of issue comments and logs. If a serving CSR appears after finalization, continue
GETs of the original management execution: while it remains active and teardown
has not started, the API repeats original-node preparation for pending CSRs.
For dedicated clusters, repeat the node preparation helper. Never bypass TLS.

Follow [serving authentication and inference evidence](serving-inference.md) for
the existing token header, per-replica checks and real shared-Service routing.

## Cleanup the whole request

For a finite run, reserve cleanup time inside the one parent deadline. Remove the
shared endpoint and all recorded child Deployments before native child teardown:

For management namespaces, refresh the namespace kubeconfig and run:

```sh
python /app/skills/skypilot/scripts/grouped_serving.py cleanup \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json
```

For dedicated clusters, retain the brokered cleanup command:

```sh
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/grouped_serving.py cleanup \
  --context "$REGISTERED_CLUSTER_CONTEXT" --receipt-file group-uids.json
```

The helper sends real UID preconditions and foreground deletion. Repeat bounded
reads/cleanup of the same receipt until `objects_absent` is true; a replacement
UID is a refusal, not a target to adopt. Then run each original child's `down`
and `cleanup-node-N`, verify its nodes, provider resources, SSM registration and
WireGuard state are absent, and read the parent status. Include failed and
interrupted children. Do not clear operation records to free an occupied slot.
For management namespaces, the API's `cleanup-node-N` owns Node deletion;
do not attempt a separate cluster-wide Node delete with the namespace token.

If the worker restarts, read the same parent's durable `workload_receipt` and
restore the local receipt with that parent's group ID, workspace, target and
fingerprint. Recheck recorded UIDs; never infer ownership from name alone. A null
UID denotes an unresolved create, requiring observation of that original intent
before any repeated create or cleanup. Preserve physical absence and native
budget/accounting settlement as separate results if the status API fails.
