# Nebius teardown on the existing SkyPilot image

`Dockerfile.nebius-existing` applies a narrow cleanup backport to the qualified
SkyPilot 0.12.3 provider source. VM deletion previously raced security-group
cleanup, and exhausted security-group deletion logged a warning but returned
success. Native `sky down` now fails when cleanup cannot be verified.

The ordinary termination path waits for the original VM IDs to return
`NOT_FOUND` before security-group cleanup. It preserves worker-only teardown and
user-managed security groups. The managed group lookup accepts only structured
`NOT_FOUND` as absence; authorization failures propagate.

Cleanup drains rules, retries security-group deletion on `FAILED_PRECONDITION`,
and then reads the exact group until it is absent. Accepted deletion alone is
not completion. All other provider errors and exhausted waits propagate through
the original SkyPilot request. A subsequent ordinary down can finish an orphaned
managed group even when no VMs remain.

The bounds are 60 VM-read rounds, 30 rule-drain rounds, eight group-delete
attempts, and 60 group-absence reads. Read/delete calls introduced by this patch
have ten-second RPC timeouts. Polling uses five seconds (two for rules); delete
retry delay doubles from five seconds up to thirty seconds. These are attempt
bounds, not a five-minute total wall-clock guarantee across multiple VMs and
paginated rule lists.

The installer checks the exact version and SHA256 of both original provider
modules before writing either. It refuses unknown or already-patched inputs.
Use the original qualified digest as `SKYPILOT_EXISTING_BASE` on future rebuilds.
It changes no provider packages, database, startup behavior or API endpoints.
Other SkyPilot versions do not use this patch.

Build through `releases/build-image.sh skypilot-api` with the reviewed source
revision and existing-base digest, following the existing candidate release
process. Container qualification checks that the actual native termination and
security-group functions call the helper. Building or merging this source does
not roll out SkyPilot. Live acceptance must separately verify native teardown
and provider absence after a real provisioned node.

Run the offline behavior tests with:

```bash
python -m pytest modules/domain-apps/superplane/tests/test_nebius_cleanup.py -q
```

The tests simulate asynchronous VMs, rule deletion and security-group deletion,
including exhaustion, permission errors, already-absent resources and preserved
BYO/worker-only behavior. The small original-function fixture exercises the real
source transformation; full provider-file hashes are enforced during the build.
