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
2. For each zero-based node index, in order, submit and observe
   `wireguard-node-0`, `wireguard-gateway-0`, `join-node-0`, then
   `finalize-node-0`. Repeat with index `1` for a two-node allocation. The API
   returns promptly with existing SkyPilot or SSM request handles. Wait for each
   original action before advancing: its response must have `observed: true`, not
   just a SkyPilot `status: SUCCEEDED`. Activation credentials stay in memory and
   the backend's encrypted native request envelope.
3. Read the returned `nodes`. Each receipt binds a distinct provider instance to
   its SSM managed-node name, Kubernetes UID, advertised gateway IP, Ready state
   and allocatable GPU count. A two-node test requires two distinct instance IDs
   and two distinct Kubernetes UIDs, each with the approved GPU count.
4. Using the registered AWS credential broker, read each exact node and apply a
   JSON Patch with a `test` of `/metadata/uid` against its receipt before adding
   `/metadata/labels/superplane.ai~1capacity` with the returned `cluster_name`.
   Do not label another node to make a pending workload run. Preserve existing
   labels and taints. This label is the returned workload's allocation selector.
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
   with UID preconditions. Submit and observe `cleanup-node-0` (and `1` for two
   nodes). These remove the original gateway peer and the operation-owned SSM
   activation/managed registration; they preserve the shared gateway and its
   preconfigured secondary addresses.
8. Continue GET polling until `operation_state` is `succeeded` and the original
   actions are all observed. Keep at least fifteen minutes inside the existing
   authorization for cleanup. An asynchronous down handle or an ended worker
   is not proof of release. Report failed or uncertain actions and retained
   resource identities without claiming a completed successful test.

The finalization action waits for the original GPU node to become Ready. If a
serving-certificate CSR needs approval, inspect the original node's CSR subject,
SANs and public-key proof first; use the installer's exact-CSR-name grant rather
than approving every cluster CSR. Installed Cilium, CoreDNS and training-operator
placement must be observed, not replaced with another deployment automatically.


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
