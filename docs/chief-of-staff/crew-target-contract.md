# Crew target and executor generation contract

Registration creates a `provisioning` inventory record and never starts a
workload or grants execution approval. The owner is the canonical
`(tenant_id, user_id)` pair, not a pod name, endpoint, caller-supplied tag or
Dev Box reference. A partial database index permits only one non-deleted row
for that pair. When a deleted executor is replaced, the new row retains its
owner and receives the next generation. `dev_box_id` remains nullable until
the separate Dev Box schema can supply an owner-preserving foreign key.

The per-user DynamoDB record uses `PK=crew#<tenant_id>#<user_id>, SK=executor`.
Its `tenantId` and `ownerUserId` must match the key; `crewLease` contains
`tenant_id`, `user_id`, `target_kind`, `target_ref`, `generation`, `expires_at`
and `endpoint`. The Crew run binding carries the same owner, generation and
`target_kind`. Existing **per-session** chat leases are not part of this key
space and are not changed. The default allowed target is `eks-pod`; the
downstream tenant-policy integration must read `crew.allowed_targets` from
trusted tenant settings, defaulting to `['eks-pod']`. This contract does not
enable EC2 provisioning. A ready EKS inventory row records the pod UID only
after trusted admission has written a matching, unexpired per-user lease.

Endpoint resolution makes a strongly consistent lease read and compares the
lease owner, generation, target kind, target reference and expiry with the ready
inventory row. No inventory row or missing/mismatched/expired lease is a fence;
the authenticated gateway target route returns `409 lease_fenced`, never an
unowned legacy pod endpoint. An unavailable lease store is an error, not an
invitation to fall back to an unverified target.

## Publication and replacement ordering

The control database is the authoritative **publication fence**. `record_ready`
mirrors the trusted lease's generation and expiry into the inventory row.
The lease writer implemented by #7203 must update/fence that row **before**
changing or deleting the DynamoDB lease; no other writer may independently
advance its generation. On renewal it must update the mirrored expiry through
the same owner/generation guard; an unmirrored renewal fails closed when the
control-store expiry elapses. `end` first changes the control row to `ending`
and clears the mirrored lease generation and expiry. Only after that commit
may a worker clean up the old DynamoDB lease or pod. Do not treat DynamoDB
TTL as revocation.

For a checkpoint or any other generation-sensitive write in this control DB,
#7202 must open a transaction, call
`CrewExecutorInventory.lock_current_generation(session, binding, now=...)`,
write the pointer for that exact owner within **that same transaction**, then
commit. The conditional update locks the row until commit, verifies tenant,
user, target kind, ready state, current generation and unexpired mirrored lease,
and excludes a concurrent end/replacement. A separate lease read followed by
an unrelated pointer transaction does **not** provide this guarantee.
The inventory migration is independent of and precedes the checkpoint schema.

Operator rollout applies the gateway migration before enabling new Crew target
admission. Live matching of a ready row and pod is a post-deployment operator
check, not proof supplied by the local fixtures.
