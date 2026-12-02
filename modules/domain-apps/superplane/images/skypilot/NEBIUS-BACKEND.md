# Existing SkyPilot backend: Nebius metadata and hybrid node steps

The standard SkyPilot server plugin hook registers four internal routes in the
existing backend process. The existing authenticated transport forwards only
these exact routes, using its existing service credential. Its health credential
cannot call them. No provider or SSH key is returned to the controller or agent.

- `GET /internal/nebius/identity` authenticates the configured provider and checks
  the installation's exact project and tenant. It returns the public credential
  UUID and provider IDs. It does not attest vault ownership or current consent.
- `POST /internal/nebius/inventory` reads all instance, disk, GPU-cluster and security-group pages in that
  project, then selects the exact allocation's SkyPilot cloud name. It returns
  instance states, addresses and attached disk IDs, disk states and attachments, GPU-cluster membership, security-group states,
  and absence observations for previously recorded exact IDs. Any incomplete
  pagination, mismatched known identity or missing attached disk refuses the read.
- `POST /internal/nebius/hybrid-action` submits only the packaged `hybrid_node`
  join/finalize or `hybrid_wireguard` node add/verify step. It verifies the current
  provider instance ID, existing SkyPilot handle and SSH endpoint, and the exact
  packaged script digest before sending private JSON over SSH stdin. The call
  returns a public request handle immediately; it does not wait for nodeadm. Gateway
  changes remain the original agent's scoped SSM steps. Node removal follows
  provider teardown; this route exposes no generic command or node-delete action.

Both POST bodies include `org_id`, `workspace_id`, `allocation_id`, `operation_id`
and `cluster_name`. The cluster name must equal the existing `sp-` capacity name
hash of `[org_id, workspace_id, allocation_id]`. The operation UUID separately
owns the script's local state marker; it is not substituted for allocation ID.

Inventory additionally accepts `cloud_cluster_name`, `instance_ids`, `disk_ids`,
`gpu_cluster_ids` and `security_group_ids`.
Record the returned cloud name and exact IDs before teardown so the inventory can
still observe them after SkyPilot removes its local handle. The response's
`ownership_basis` is `exact-allocation-cloud-name`: these reads do not invent
provider operation labels. Successful SkyPilot status alone proves neither GPU
workload success nor deletion of the recorded provider resources.

Hybrid submissions additionally require `instance_id`, `script`, `script_sha256`,
`request_id`, `deadline`, public `binding` and private `input`. The caller records
its UUID and handle before submission. `deadline` is an approved UTC epoch second
no more than 900 seconds ahead. The input is the documented private JSON for the selected canonical
skill script. Activation material is never put in a task, environment, shell
command, request result or persistent log. Script stdout is bounded and its
public result fields are allowlisted. Timeout or disconnect is an incomplete
operation: inspect the original instance and node state instead of automatically
replaying a join.


`POST /internal/nebius/hybrid-action-status` reads only that original request and
returns its public handle, state and validated script result. It never returns
request bodies, exception details, logs or credentials. A missing request is an
uncertain observation, not proof that a provider action did not happen.

Long actions use SkyPilot's existing LONG request scheduler, worker and request
storage, with retries disabled. Before enqueue, the plugin encrypts private input
with AES-GCM using an HKDF-derived key from the existing backend-only mounted
Nebius credential. The persisted request body contains only public binding and
ciphertext. Authenticated associated data binds the full allocation/operation,
instance, script hash, request UUID and deadline. The fixed request entrypoint
decrypts only in memory and sends private stdin to the canonical script. There
is no separate key store, broker, queue or ADP worker. The two public SkyPilot user
environment fields are derived using the same capacity-name hash as launch.

The deadline is checked before enqueue, at worker entry and immediately before
SSH. On the node, GNU timeout bounds the entire script process group to the
remaining UTC window, including nodeadm; the local SSH call is bounded too.
Provider nodes must have their normal synchronized UTC clocks. Reusing a request
UUID only reads its matching original record and never enqueues another action.

The image packages byte-identical copies of the canonical skill scripts reviewed
in PR #10362 (source commit `af205d76`). The image's `hybrid/manifest.json` locks
their digests; the build validates them. Source maintainers must update the
canonical skills and their packaged copies together. This image build context is
`images/skypilot`, so the Dockerfile cannot copy files from the sibling skill tree.

The existing installation renderer adds public `nebius-connection.json` to the
backend bootstrap ConfigMap. The private key remains in its existing backend-only
Secret mount. Installing the credential can precede this runtime image update;
the plugin refuses requests until its public binding is present. Updating a local
installation environment does not automatically synchronize a protected CI S3
environment; the deployment owner must preserve the same selected connection in
the canonical environment used for subsequent releases.

The caller still enforces workspace authorization, current selected credential
owner consent, operation policy and cleanup. The service-token transport and
capacity-name check are not substitutes for those existing checks. Installing a
key does not create automatic vault revocation or rotation synchronization.
