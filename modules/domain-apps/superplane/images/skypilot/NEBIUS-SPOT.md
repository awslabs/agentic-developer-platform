# Nebius Spot pricing compatibility

Nebius rejects new preemptible VMs without an explicit pricing model. The
SkyPilot 0.12.3 adapter set `preemptible` and deprecated `priority`, but omitted
that model. This fails before allocation and says nothing about available capacity.

The existing-version recipe backports the new-instance policy from SkyPilot
0.14.3: remove `priority` and set `follows_spot_price=FollowsSpotPriceSpec()` only
when `use_spot=True`. On-demand requests retain their existing default pricing.
It does not change existing VMs or their pricing consent.

Both maintained image recipes pin the checksum-verified Nebius SDK 0.6.12 wheel,
the SDK minimum required by upstream SkyPilot 0.14.3. The former SDK 0.3.70 lacks
the pricing field. Installation uses `--no-deps` and `pip check`; the existing
dependency environment must satisfy the new SDK. SkyPilot, its database format,
credential wiring and maintained cleanup behavior remain on the selected recipe.

The backport accepts only the exact 0.12.3 provider bytes after the cleanup patch.
Build from the original qualified base through the existing release entrypoint;
an already patched image is not a replacement for that input.

Container qualification executes the installed `utils.launch` for Spot and
on-demand with real SDK/protobuf classes and intercepted provider calls. It
round-trips serialized requests, verifies the Spot pricing oneof, and compares
all remaining fields for equality. The existing remote-wheel test also checks
that the patched provider source is included in the wheel sent to nodes.
These offline checks do not prove live Spot capacity; a normal approved launch
and verified teardown remain the live acceptance test.

References: [Nebius preemptible VMs](https://docs.nebius.com/compute/virtual-machines/preemptible)
and the `sky/provision/nebius/utils.py` launch implementation in the published
SkyPilot 0.14.3 wheel (SHA256
`8ff60b16ff13c80a9a2a6fbe133fb23955834bbe493739f8e8ff3d9f6294de1b`).
