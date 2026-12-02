# AWS capacity outside the EKS region

For "Run this workload on AWS Spot wherever you find capacity", prefer the
registered profile whose `placement` is `native-aws-v1`. The user does not need
to name a region, AMI, VPC or instance type. Build one AWS/Spot resource request
with no region restriction. SkyPilot selects the instance, region, native GPU
image and default networking, and performs its own capacity fallback. The agent
still researches whether that image suits the workload; automatic placement is
not image compatibility evidence. The agent does not run a manual sequence of
regional launches.

The registered EKS cluster remains fixed. After SkyPilot launches capacity, the
execution API records its actual compute region and owned instance/network
binding, then uses the existing WireGuard and nodeadm scripts. EKS and SSM
activation continue to use the cluster region. Never substitute it for the actual
compute region in evidence or cleanup.

The native profile keeps the existing minimal global EC2 instance profile. Node
credentials still come from the existing hybrid activation. The API requires the
native guard and cleanup capability before launch; missing capability or AWS
permission is an execution prerequisite failure, not a reason to fall back to a
parallel EC2 launcher.

## Research and select an AMI

- Consult the [AWS GPU instance guidance](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/gpu-instances-started.html)
  and [DLAMI release notes](https://docs.aws.amazon.com/dlami/latest/devguide/appendix-ami-release-notes.html).
  For container workloads, evaluate an AWS Deep Learning Base GPU AMI; a
  framework-specific AMI is useful when the workload uses its host environment.
  Respect an explicit user image requirement and consider other images as needed.
- Query EC2 `describe-images` in eligible compute regions, checking publisher,
  availability, architecture, release date and deprecation. For AWS DLAMIs use
  `Owners=amazon`; public SSM parameters documented by the selected image family
  can resolve its current regional IDs. Resolve and record the concrete release
  and IDs for the plan rather than relying on an unrecorded moving `latest` value.

In the proposal, identify the family/release, publisher and regional IDs where
known, with sources explaining workload compatibility and any uncertainty.
Keep exact launch configuration in the existing private handoff. Regional AMI IDs
must not force a single region when the user permits flexible placement.

Check what the installed execution path supports before claiming the image is
selected. The current `native-aws-v1` path delegates the image to SkyPilot and
rejects caller `image_id` overrides; putting a recommended AMI in issue text does
not change that selection. Use a compatible installed image-selection path where
available. If the chosen image cannot be expressed, report that specific gap in
the proposal; do not silently launch a known-incompatible default or bypass the
existing execution API with a separate EC2 launcher. Record the actual instance's
`ImageId` after placement and verify CUDA before loading the full workload;
published package support does not establish that a booted node is ready.

## Interpret regional preferences

"Prefer Europe, allow elsewhere" is a soft preference. Keep other regions
eligible, explain that SkyPilot optimizes available choices, and report whether
the actual placement matches that preference. Ordering `any_of` does not promise
Europe-first attempts. Do not silently turn a preference into a hard restriction.

"Only Europe" is a hard restriction. Use an available regional profile that
satisfies it and retain that restriction in the approved handoff. If no such
profile is available, report the prerequisite gap rather than use unrestricted
native placement. Existing regional profiles remain valid alternatives when the
user explicitly limits placement. With no region requirement, prefer native AWS
placement when installed and admissible; never claim this capability merely
because a profile appears in discovery. Report an actual admission refusal. A
shared capacity parent may explicitly approve suitable installed regional
profiles as alternatives; use those within its bounds without pretending they
provide unrestricted SkyPilot placement. Do not change an existing child plan.

## Discover installed choices

Use the existing authenticated ADP CLI. Serving is the default; batch profiles
include CUDA checks and other finite GPU jobs:

```sh
adp superplane deploy profiles --workspace "$WORKSPACE_ID" --workload-kind serving --json
adp superplane deploy profiles --workspace "$WORKSPACE_ID" --workload-kind batch --json
```

These read the existing `deployment-profiles` and `batch-profiles` endpoints.
For registered workspaces, each choice includes its profile ID, provider, Spot
setting, compute regions, accelerator choices, node/GPU limits, CPU, memory,
disk, image, model or batch options, and maximum runtime/cost. Use the returned
`execution_mode` for the subsequent preview/create request when it is non-null.
`can_submit` reports current admission eligibility; `capacity_verified: false`
means the catalog does not establish GPU availability. Preview, approval and
normal execution checks still apply. A batch profile will not appear in the
serving catalog.

Use the selected profile's host settings when generating its handoff, including
for native placement. `capacity_task.py --cpus`, `--memory-gb` and `--disk-gb`
take the returned `cpus`, `memory_gb` and `disk_size`; CPU and memory render with
a trailing `+`. Values from another profile can fail validation even when they
request more RAM. Correct a construction mismatch before abandoning native
placement; if the workload actually needs more host capacity, select a suitable
profile rather than silently reducing that requirement.

The catalog's `target` object identifies the registered EKS cluster. In CLI JSON
it is under `detail.target`. Set `handoff.operation.target` to
`target.cluster_name` and `handoff.operation.eks_region` to `target.region`.
Use these returned values exactly; a workspace name or alias is not the cluster
name. For native placement, set `allowed_regions` to `[]` and
`join_path_by_region` to `{}`: the compute region is unknown before launch, and
the native profile always uses the existing hybrid joining path, including when
SkyPilot happens to select the cluster region. For existing regional profiles,
retain their regional restrictions and joining paths; those compute regions may
differ from `target.region`.
If the catalog does not return target metadata, stop and report the discovery gap
rather than guessing cluster identity or its region.

## Plan and execute

Post the placement policy, target cluster, GPU requirements, Spot choice,
workload test, allowance and cleanup deadline before provisioning. Use the
ordinary registered preview/approval/create flow with the selected profile.
Follow [node preparation](node-preparation.md) before a paid launch, selecting
the path from the admitted execution's `management_namespace` flag. Management
namespaces export a namespace kubeconfig for workloads and let execution GETs
perform API-owned Node labels and serving CSR approval during finalization;
do not run `prepare_nodes.py` or request cluster-wide Node credentials. Dedicated
clusters retain registered broker access and the helper on original node receipts.
Do not rewrite a previously approved same-region plan to make it hybrid.

For management namespaces, run `scripts/setup_network.py` after the original
launch, as described in the skill. It reports live per-node progress and completes
the following existing sequence before the agent starts a workload. Dedicated
clusters retain their brokered node preparation.

The [hybrid execution sequence](nebius-issue-execution.md) remains: `launch`, then each
node's `wireguard-node-N`, `wireguard-gateway-N`, `join-node-N` and
`finalize-node-N`. Preserve node UIDs, approve only their verified serving CSRs,
check Ready/GPU capacity, run the approved workload, and retrieve its actual logs
through a fresh namespace kubeconfig for management workspaces or the registered
broker for dedicated clusters. The AWS adapter verifies each EC2 instance's
account, region, operation ownership, approved purchase lifecycle and SkyPilot SSH runner.
Activation credentials remain private; never put them in issue comments or YAML.

Use the same operation's `down` and `cleanup-node-N` actions and final observation
to remove its EC2 capacity, workload/Node objects and gateway/SSM bindings. Keep
the shared regional network, gateway and other allocations intact.
For management workspaces, `cleanup-node-N` also performs the original Node
deletion; no separate cluster-wide Node delete is needed from the issue agent.
A launch that never obtained capacity still needs its original failure/cleanup receipt;
an empty SkyPilot list alone is not settlement proof.

## Observe one native request

The native profile reports `regions: []` and `placement: native-aws-v1`; this
means SkyPilot chooses AWS placement, not that a regional prerequisite map is
missing. Use the normal helper without `--region`, then the ordinary registered
preview, approval, create and execution actions. Preserve the original launch
request ID after response loss and poll it; never submit another launch while
that request is active.

Read the actual compute region from the execution response after placement is
observed. Continue the same operation's join, GPU/workload checks and cleanup.
A failed native request must reach its own verified cleanup outcome before any
new attempt. Keep the request's remaining allowance and deadline; do not change
provider, GPU requirements or Spot to on-demand without user authorization.

Distinguish capacity failure from IAM denial, missing subnet/image configuration,
or join failure. Configuration errors need correction rather than repeatedly
submitting the same request in more regions. If SkyPilot exhausts eligible
capacity, report its actual capacity or installation failure. Region offerings and
Spot price listings do not prove current capacity.

Cross-region EC2 hybrid joining has been demonstrated by AISuperPlane, but
[AWS does not support cloud-hosted EKS Hybrid Nodes](https://docs.aws.amazon.com/eks/latest/userguide/hybrid-nodes-overview.html).
Do not describe this topology as AWS-supported or confuse a successful node join
with a completed workload/cleanup test.


## Explicit native On-Demand attempts

When the user authorizes On-Demand, select an installed native On-Demand profile
and omit `--spot` from the capacity helper. SkyPilot still chooses the region,
instance type and image. The profile and sealed preview must both specify
On-Demand; the executor checks the actual EC2 lifecycle against that choice.
Regional profiles remain Spot-only.

If both purchasing modes are allowed and Spot is exhausted, settle the previous
attempt before creating and approving a separate On-Demand preview. Never modify
or reuse the earlier Spot approval for an On-Demand launch.
