# Existing management cluster hybrid networking

This root prepares the existing SkyPilot/WireGuard execution path for four hybrid
nodes. It owns two new IAM roles, the gateway instance profile, one HYBRID_LINUX
entry, one small gateway with an encrypted disk and public EIP, one ENI with four
secondary IPv4 aliases, its security group, and exact Pod-CIDR routes, DNS ingress and private API TCP443 ingress.
It never owns the existing EKS cluster, VPC, subnets, route tables or security
groups. Only its individual routes and ingress rules are owned here.

Supply the exact account, region, cluster, installation name prefix, existing
public subnet, reviewed Ubuntu 24.04 amd64 AMI, reserved tunnel `/24` and Pod
`/22`, and actual management/API/Auto Mode route tables and CoreDNS security
groups. The default `t3.medium` supports the primary plus four secondary IPv4
addresses; smaller instances must still pass the actual interface-capacity check.
The cluster must already expose a private `eks.amazonaws.com` API endpoint and
have one IPv4 VPC CIDR. The existing public subnet must have an internet-gateway route. Read its effective
route table before the saved plan. The root does not create public networking.

Initialize with a private S3 backend owned by this installation. If the authorized
IAM coordinator creates the exact new role, policy attachments, instance profile
and access entry first, import those delegated objects at the addresses declared
in `main.tf`. Never import a pre-existing platform node role or another owner's
gateway. Review the plan for only the new objects, exact route/ingress additions
and IAM no-ops. Apply the saved plan, then verify a no-op replan. Gateway replacement
and registered identity replacement are refused during routine updates.

The gateway generates its WireGuard private key locally during cloud-init. Only
read `wg show wg0 public-key` through the exact gateway's SSM channel after
`cloud-init status --wait` succeeds. Never print/read the private configuration.
The bootstrap configures WG forwarding, narrow tunnel-to-VPC SNAT and a DNS
forwarder listening only on WG, forwarding only `eks.amazonaws.com` to the VPC
resolver. The existing executor script owns all per-allocation peer, alias and
kubelet/VXLAN DNAT operations. No gateway shell daemon or additional lifecycle
controller is introduced. The canonical gateway script is compressed into user-data
with a checked EC2 size bound. A boot oneshot replays active, root-private ownership
markers through the same guarded commands; removed-allocation markers are skipped
so an old slot cannot delete a newer allocation after reboot.

Export the root outputs to private files. Through the existing EKS owner's
installation authority, add the `remote_network_config` output with
`aws eks update-cluster-config --remote-network-config file://...`, preserving
all other cluster settings and public access CIDRs. Wait for the exact update
to succeed and verify both lists. Reflect this configuration in the existing
cluster owner's desired inputs; do not import the shared cluster into this root.

For Kubernetes 1.35, use upstream nodeadm `v1.0.20`, SHA256
`d5f50ab0363aa93488807c53e64c122cce31679370356fd78d614dc123f84023`.
Its published Kubernetes manifest includes 1.35 artifacts. Reuse the existing
Ubuntu 24.04 image/package pins and use `kubernetes_version: "1.35"`; do not copy
the old cluster identity or 1.33 setting. Preserve the original explicit
`node-ip-validation` / `cni-validation` exceptions required by the VPC-alias
DNAT path. The node's advertised alias intentionally belongs to the gateway VPC,
while the EKS remote-node CIDR is the disjoint WireGuard tunnel range.

Auto Mode's node-level DNS remains functional and unchanged. Non-Auto Mode nodes
also need traditional CoreDNS. Install the EKS CoreDNS addon pinned to
`v1.13.2-eksbuild.75` with `coredns_configuration`; AWS reports compatibility with
1.35 and compute types `auto` and `hybrid`. Observe its kube-dns Service and
ready endpoints, and retain before/after DNS results from an existing Auto Mode
Pod. It serves the usual cluster DNS IP for hybrid kubelets; do not replace Auto
Mode's node resolver or CNI. Two CoreDNS replicas run on persistent Auto Mode
capacity, independent of disposable GPUs.

Use `cilium_values` with the AWS chart
`oci://public.ecr.aws/eks/cilium/cilium --version 1.18.3-0`, digest
`sha256:aa453a7440435d3ec553515ca613b9167048d2f921c8c3e33dcdb7c31b921bb8`.
Always pin the exact kubecontext when rendering/applying with Helm. Agents run
only on `compute-type=hybrid`; the operator is an ordinary Pod on Auto Mode.
The agent and its API-using init containers mount the host's
`/run/systemd/resolve/stub-resolv.conf` read-only at `/etc/resolv.conf` through
supported chart `extraVolumes`/`extraVolumeMounts`. They share the host network,
so `127.0.0.53` reaches host resolved and its EKS-only WireGuard DNS route before
Cilium Service routing exists. This is necessary because nodeadm's Ubuntu
kubelet default uses the non-stub resolver file, which loses per-domain routing.
The operator remains an ordinary Auto Mode Pod with functioning cluster DNS.
Its health endpoint explicitly binds `0.0.0.0:9234` so kubelet probes can reach
the Pod IP; the AWS chart otherwise retains a loopback-only listener.
The Ubuntu kernel must be >= 5.10. Cilium's kube-proxy replacement serves hybrid
nodes without installing kube-proxy on Auto Mode. The VPC native-routing CIDR
preserves Pod source IPs toward Auto Mode; ordinary internet traffic still uses
masquerading. No BGP component is needed for four static peers.

Apply the `device_plugin` output in the same pinned kubecontext. It reuses the
existing digest-pinned NVIDIA DaemonSet and adds a hybrid-only selector. Confirm
`nvidia.com/gpu` is allocatable before reporting GPU readiness.

Register additive profiles using the actual gateway output and public key,
`hybrid_identity`, `allowed_cidrs`, four distinct `nodes` slots, and the two opt-ins
`private_api_dns: true` and `remote_pod_cidr: <the installed Pod /22>`.
The node's persistent wg-quick hooks restore its original dummy-interface VPC
alias after reboot and route only EKS names to the WG DNS forwarder. Finalize reads the original Node-owned CiliumNode's single Pod slice,
validates its Node UID and installed pool, then configures that slice on the
existing peer. The gateway refuses overlaps, foreign routes and reassignment;
cleanup removes the original slice together with its peer. The VPC's one `/22`
route reaches the gateway and the exact per-node `/24` routes reach the peers.

Grant Product execution access through the canonical
[`execution-prerequisites/hybrid-execution.tf`](../cluster-connectivity/execution-prerequisites/hybrid-execution.tf)
policy (reused here through a source symlink): exact Product role, registered workspace, new hybrid node role and access
entry, and the output gateway instance. It grants SSM activation lifecycle,
workspace-tagged deregistration, exact PassRole-to-SSM, and RunCommand only on
that gateway. After gateway creation, set this root's `connection_name` and
`hybrid_execution` using these actual identities, then review the two additive
policy/attachment resources. This composition avoids creating the unrelated
native-role and singleton SSM-document resources from the original root.
For repeatable workloads, omit `hybrid_execution.activation_cleanup_window`:
setup grants regional activation cleanup together with activation creation.
An existing temporary window requires one reviewed policy update to remove it;
subsequent workload runs need no IAM expiry extension. Native request, ownership
and budget validation remain unchanged.
Preserve existing native/other-connection state and inputs. No AWS
regional compute prerequisites are needed for an all-Nebius run.

For AWS Spot workloads, also set `aws_native_placement` with the same Product
role, explicit public AMI publishers, and this installation's
`${name_prefix}-aws-spot-node` role and instance-profile ARNs. The root creates
that empty EC2 role/profile and attaches the canonical native-placement policy
to the Product role. The existing SSM node role and gateway are unchanged.
Review four additive resources against the original backend; preserve the
installed gateway template during an existing installation's IAM-only update.
Use `installation/aws_hybrid_profiles.py` to render an additive native Spot
profile from the management selector, hybrid settings and workload bounds,
with the new instance profile. Install it through the existing profile projection
path. SkyPilot chooses AWS placement; each run retains native approval and
budget checks, and cleanup uses the existing API.

Source validation is `terraform init -backend=false && terraform test`; tests use
mock providers and create nothing. Live acceptance must separately prove an
Auto Mode-origin request through a normal Service to a hybrid Pod, hybrid Pod
DNS/private API/external HTTPS, four-node readiness and inference/load results.
Port-forward alone does not prove Service routing. Keep the shared gateway/routes
after allocation cleanup until the installation owner explicitly retires them.

Primary references: [mixed compute](https://docs.aws.amazon.com/eks/latest/userguide/eks-compute.html),
[Auto Mode DNS](https://docs.aws.amazon.com/eks/latest/userguide/auto-networking.html),
[hybrid Cilium](https://docs.aws.amazon.com/eks/latest/userguide/hybrid-nodes-cni.html),
[nodeadm](https://docs.aws.amazon.com/eks/latest/userguide/hybrid-nodes-nodeadm.html),
[existing-cluster remote networks](https://docs.aws.amazon.com/eks/latest/userguide/hybrid-nodes-cluster-update.html).
