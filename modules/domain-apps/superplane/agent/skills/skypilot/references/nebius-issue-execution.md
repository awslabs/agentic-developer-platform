# Nebius hybrid capacity through the original issue agent

Use the installed Nebius profile and the current issue's approved deployment.
The profile pins the personal compute connection, provider project/region, Spot
choice, physical GPU count per node, node count, runtime and budget. AWS credentials
still come from the registered EKS connection. Never export Nebius keys to the
worker or put SSM activation codes into commands, task files, issues or logs.

Use `adp superplane deploy execution --workspace "$WORKSPACE_ID" --id
"$DEPLOYMENT_ID" --action ACTION --yes --json` for each action below. Omit
`--action` to observe. Every mutation requires the original live issue run and its
current consent. Read the same deployment after a lost reply; do not create a new
operation or invent another request ID. Retain the original provider request IDs.

1. Submit `launch`. Poll until the original launch is observed successful. SkyPilot
   chooses and provisions the requested capacity; this alone does not join EKS.
   SkyPilot can return before detached prerequisite setup finishes. The first
   native WireGuard request waits within its existing deadline for the root-owned,
   exact operation/allocation setup-complete marker written only after all pinned
   prerequisites succeed. A missing, malformed or foreign marker cannot advance
   joining; do not replace it manually or treat launch status as setup proof.
2. For each zero-based node index, submit and observe `wireguard-node-0`,
   `wireguard-gateway-0`, then `join-node-0`. Require `observed: true` for each
   before submitting the next action; native `status: SUCCEEDED` alone is not
   sufficient. Submit `finalize-node-0` and continue GET polling. Activation
   credentials stay in memory and the backend's encrypted native request envelope.
3. During finalization polling, read the returned `nodes` immediately. A receipt
   can appear with zero allocatable GPUs while finalization is still
   `observed: false`. Using the registered AWS credential broker, read that exact
   node and apply a JSON Patch that tests `/metadata/uid` against its receipt,
   then adds `/metadata/labels/superplane.ai~1capacity` with the returned
   `cluster_name`. This enables the installed, allocation-scoped NVIDIA device
   plugin to schedule. Do not wait for GPU readiness before adding this label:
   readiness depends on the plugin. Preserve existing labels and taints, and
   never label another node to make a pending workload run.
4. Continue polling until that original finalization is `observed: true` and its
   node is Ready with the approved allocatable GPU count. Repeat steps 2–4 for
   every remaining zero-based index in the approved node count. Each receipt binds a provider instance to its
   SSM managed-node name, Kubernetes UID and advertised gateway IP. A two-node
   test requires two distinct instance IDs and Kubernetes UIDs; only after both
   pass these checks may the workload run.
5. Apply the returned approved workload in the registered namespace. Record its
   original Job/Pod UIDs and verify its placement on those exact node UIDs. Use
   actual `kubectl logs` and `kubectl exec` through the registered connection;
   this exercises the EKS-to-WireGuard kubelet path. CUDA success does not prove
   model inference or distributed training. Require the requested model's real
   model-list, chat and tool-call responses, or both ranks' NCCL results.
6. Remove the operation's own workload objects using UID preconditions. Submit
   `down` and observe the original request. The API checks provider instances,
   disks, security groups and GPU clusters, not just the SkyPilot job status.
7. After provider absence, delete only the recorded original Kubernetes nodes,
   with UID preconditions. Submit and observe `cleanup-node-0` for every approved node index. These remove the original gateway peer and the operation-owned SSM
   activation/managed registration; they preserve the shared gateway and its
   preconfigured secondary addresses.
8. Poll with `adp superplane deploy execution --workspace "$WORKSPACE_ID"
   --id "$DEPLOYMENT_ID" --json`
   **without `--action`**: this final GET settles the operation after cleanup.
   Continue until `operation_state` is `succeeded` and the original
   actions are all observed. Keep at least fifteen minutes inside the existing
   authorization for cleanup. An asynchronous down handle or an ended worker
   is not proof of release. Report failed or uncertain actions and retained
   resource identities without claiming a completed successful test.

The finalization action waits for the original GPU node to become Ready. If a
serving CSR needs approval, use the installed `approve_serving_csr.py` helper
with the existing registered-cluster authentication. The hybrid execution RBAC
already grants only the serving signer, so no per-run operator grant is needed.
Create a private evidence JSON from the original join/activation and observed
Node binding, never from the candidate CSR:

```json
{
  "node_name": "mi-0123456789abcdef0",
  "managed_instance_id": "mi-0123456789abcdef0",
  "node_uid": "original-node-uid",
  "provider_id": "eks-hybrid:///us-east-1/example-cluster/mi-0123456789abcdef0",
  "advertised_ip": "192.0.2.10"
}
```

Before finalization has returned, obtain the Node UID by reading the exact
original SSM node name and verifying its provider ID against the registered
cluster and the operation's original activation. Use the advertised IP from the
original WireGuard/join receipt. Discovery may list CSRs, but only consider the
request authenticated as `system:node:<that original SSM ID>`.

For an already returned API node receipt, map `name` to `node_name`, `uid` to
`node_uid`, `gateway_vpc_ip` to `advertised_ip`, and retain `provider_id` and
`managed_instance_id` unchanged. These are independently correlated execution
identities; do not infer a different provider ID from a CSR.

```bash
python /app/skills/skypilot/scripts/approve_serving_csr.py \
  --context "$REGISTERED_CLUSTER_CONTEXT" --node-evidence "$NODE_EVIDENCE" \
  --csr "$ORIGINAL_CSR_NAME" --approve
```

Omit `--approve` for validation only. The helper validates signature, subject,
SANs, usages and original live Node identity, and rejects a changed or decided
CSR. Its approval update carries the original CSR UID/resourceVersion.
Installed Cilium, CoreDNS and training-operator placement must be observed, not
replaced with another deployment automatically.


The pinned acceptance helpers ship alongside this skill; no separate checkout is
required. With `PYTHONPATH=/app/skills/skypilot/scripts`, import
`workload_baselines.nebius`. For GPU, validate exact Job-owned Pods and original
Node UIDs with `owned_pods`, then `verify_gpu` against their actual logs. For
Qwen, execute `qwen_probe_command()` inside the exact owned Pod, retain the real
`ADP_QWEN_RESULT`, and wait for successful Job completion. For NCCL, call
`rendezvous` with the original Job, its indexed Pods and saved Node UIDs, execute
`rendezvous_command` in both exact Pods, and require `verify_nccl` on fresh
successful Pods and both original rank logs. These checks never create or select
new capacity; they validate the approved workload already returned by the API.

If a provider action fails after a gateway change, wait for all original native
requests to become terminal, then use the same `down` and the affected node's
`cleanup-node-N` action. Failed provisioning cannot block removal of an already
owned gateway binding. An unresolved activation creation or provider submission
still requires examination of that original intent; never issue a duplicate or
report successful settlement while its outcome is unknown.
