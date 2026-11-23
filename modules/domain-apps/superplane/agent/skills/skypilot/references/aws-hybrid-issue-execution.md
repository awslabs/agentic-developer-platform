# AWS Spot capacity outside the EKS region

A request such as "Run this workload on AWS Spot wherever you find capacity"
does not restrict compute to the workspace cluster's region. Discover the
installed AWS hybrid profiles for that workspace, intersect their regions with
the user's constraints, and choose a candidate that meets the workload's GPU
memory, CPU and runtime requirements. Keep the user's request in plain language;
profile IDs and generated handoff files are agent implementation details.

The cluster remains the same. SkyPilot provisions EC2 in the selected compute
region. The existing WireGuard gateway and nodeadm scripts join it to the
registered EKS cluster. SSM activation and EKS operations use the **cluster
region**, while EC2 inventory and deletion use the **compute region**. Never
replace one with the other in API requests or evidence.

Each installed profile names one compute region, its pinned NVIDIA Ubuntu image,
VPC/subnets/security group and a minimal EC2 instance profile. It also carries
the existing hybrid descriptor, generic accelerator requirements and workload
bounds. The EC2 profile has no SSM/EKS permissions: the node joins through the
existing hybrid activation. This avoids automatic EC2 SSM registration competing
with the nodeadm identity. SkyPilot chooses the instance within the selected
resource constraints; the agent does not create instances with a parallel EC2
launcher.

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

The catalog's `target` object identifies the registered EKS cluster. In CLI JSON
it is under `detail.target`. Set `handoff.operation.target` to
`target.cluster_name` and `handoff.operation.eks_region` to `target.region`.
Use these returned values exactly; a workspace name or alias is not the cluster
name. The selected profile's `regions` describes compute placement and may differ
from `target.region`. Derive `join_path_by_region` using the cluster region:
AWS compute in that region uses `native`; remote compute uses `hybrid`.
If the catalog does not return target metadata, stop and report the discovery gap
rather than guessing cluster identity or its region.

## Plan and execute

Post the selected compute region, target cluster, GPU requirements, Spot choice,
workload test, allowance and cleanup deadline before provisioning. Use the
ordinary registered preview/approval/create flow with the selected profile.
Do not rewrite a previously approved same-region plan to make it hybrid.

Use the same execution actions and node/workload checks as the
[hybrid execution sequence](nebius-issue-execution.md): `launch`, then each
node's `wireguard-node-N`, `wireguard-gateway-N`, `join-node-N` and
`finalize-node-N`. Preserve node UIDs, approve only their verified serving CSRs,
check Ready/GPU capacity, run the approved workload, and retrieve its actual logs
through the registered cluster. The AWS adapter verifies each EC2 instance's
account, region, operation ownership, Spot lifecycle and SkyPilot SSH runner.
Activation credentials remain private; never put them in issue comments or YAML.

Use the same operation's `down` and `cleanup-node-N` actions and final observation
to remove its EC2 capacity, workload/Node objects and gateway/SSM bindings. Keep
the shared regional network, gateway and other allocations intact. A launch
that never obtained capacity still needs its original failure/cleanup receipt;
an empty SkyPilot list alone is not settlement proof.

## Try another region when capacity is unavailable

The deployed SkyPilot version does not reliably retain different network
overrides for alternatives inside one launch. Select one installed regional
profile per attempt. Do not generate a multi-region `any_of` task for this
registered hybrid execution path. SkyPilot may try eligible AZs in that region.

If the provider reports insufficient capacity, post that result, let the original
attempt finish its cleanup and settlement, then prepare the next installed
regional profile through the same issue agent. Keep the request's remaining
allowance and deadline across attempts: a new profile does not reset either.
Obtain the normal approval for the new concrete plan when required; a previous
plan's approval cannot be transferred. Never fall back to on-demand, another
provider or a different GPU requirement without authority from the request.

Distinguish capacity failure from IAM denial, missing subnet/image configuration,
or join failure. Configuration errors need correction rather than repeatedly
submitting the same request in more regions. If no eligible installed region
remains, report the specific capacity or installation gap. Region offerings and
Spot price listings do not prove current capacity.

Cross-region EC2 hybrid joining has been demonstrated by AISuperPlane, but
[AWS does not support cloud-hosted EKS Hybrid Nodes](https://docs.aws.amazon.com/eks/latest/userguide/hybrid-nodes-overview.html).
Do not describe this topology as AWS-supported or confuse a successful node join
with a completed workload/cleanup test.
