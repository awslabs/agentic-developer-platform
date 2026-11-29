# Nebius hybrid capacity through the original issue agent

Use the installed Nebius profile and the current issue's approved deployment.
The profile pins the personal compute connection, provider project/region, Spot
choice, physical GPU count per node, node count, runtime and budget. AWS credentials
still come from the registered EKS connection. Never export Nebius keys to the
worker or put SSM activation codes into commands, task files, issues or logs.

Before launch, follow [registered access and node preparation](node-preparation.md)
for the admitted execution's `management_namespace` flag. Management namespaces
use the exported namespace kubeconfig for workloads and API-owned Node/CSR
preparation. Dedicated clusters use the existing AWS broker connection for
Kubernetes access. Provider credentials continue through the existing connection.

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
3. During finalization polling, save the returned execution response as soon as
   its original `nodes` receipts appear, even with zero GPUs and `observed: false`.
   For management namespaces, the execution API verifies original node identity,
   applies the capacity label and approves validated serving CSRs; continue GETs
   and do not run `prepare_nodes.py`. For dedicated clusters, run the
   [node preparation helper](node-preparation.md) through the registered AWS
   broker. It applies the capacity label using the returned **`cluster_name`**
   and approves validated serving CSRs. Do not wait for GPU readiness before
   this label: the device plugin needs it.
4. Continue GET until finalization is `observed: true` and the original node is
   Ready with the approved allocatable GPU count. Preserve distinct instance and
   Node UIDs for every requested node. Interleave independent children while
   preserving each node's action order. Start independent serving replicas on the
   first usable nodes; a coupled multi-node batch job waits for all its ranks.
5. Apply the returned approved workload in the registered namespace. Observe
   progress as appropriate for the workload. The hosted agent runtime automatically
   renews each active execution every minute, independently of workload type or
   tool calls. Renewal retains the original runtime deadline and stops on terminal
   state, cancellation or loss of authority. Runtime logs report each operation’s
   lease expiry and renewal failures. A non-hosted client must poll execution
   at least every five minutes while its workload is active.
   Record its original Job/Pod UIDs and verify placement on those exact node UIDs. Use
   actual `kubectl logs` and `kubectl exec` through a fresh namespace kubeconfig
   for management workspaces or the registered broker for dedicated clusters;
   this exercises the EKS-to-WireGuard kubelet path. CUDA success does not prove
   model inference or distributed training. For serving, use the installed
   [authentication and inference contract](serving-inference.md). Require the requested model's real
   model-list, chat and tool-call responses, or both ranks' NCCL results.
6. Remove the operation's own workload objects using UID preconditions. Submit
   `down` and observe the original request. The API checks provider instances,
   disks, security groups and GPU clusters, not just the SkyPilot job status.
7. After provider absence, dedicated clusters delete only the recorded original
   Kubernetes nodes with UID preconditions. For management namespaces, Node
   deletion belongs to the API's `cleanup-node-N`; do not issue a separate Node
   delete with the namespace token. For both modes, submit and observe
   `cleanup-node-N` for every approved node index. These remove the original
   gateway peer and the operation-owned SSM
   activation/managed registration; they preserve the shared gateway and its
   preconfigured secondary addresses.
8. Poll with `adp superplane deploy execution --workspace "$WORKSPACE_ID"
   --id "$DEPLOYMENT_ID" --json`
   **without `--action`**: this final GET settles the operation after cleanup.
   Continue until the operation settles (`succeeded` for success, or `failed`
   for a cleaned failed attempt) with `cleanup_confirmed: true`. Record
   `budget_released` separately; failed state alone is not absence proof. Keep at least fifteen minutes inside the existing
   authorization for cleanup. An asynchronous down handle or an ended worker
   is not proof of release. Report failed or uncertain actions and retained
   resource identities without claiming a completed successful test.

For dedicated clusters, the [node preparation helper](node-preparation.md)
consumes original API receipts
and reuses `approve_serving_csr.py` for full cryptographic and live identity
validation. Re-run it against fresh receipts if serving CSRs appear later. Management
namespaces continue GETs of the original execution: the API repeats preparation
after finalization while the operation is active and teardown has not started.
Do not switch to the dedicated helper. Node preparation does
not replace installed Cilium, CoreDNS, training operators or final execution GETs.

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

If the provision lease has already expired, use the existing teardown preview,
native cleanup approval and deployment DELETE after source recovery fencing.
Then use the same deployment execution endpoint: it selects the approved cleanup
operation and its new lease. Submit `down`, observe provider absence, and submit
each `cleanup-node-N` as above. This cleanup plan contains no launch or join steps
and works with the paid worker paused. An old approval for a different preview
must not be reused.
