# Reuse the original hybrid node steps

`scripts/hybrid_node.py` and `scripts/hybrid_wireguard.py` port the nodeadm,
NVIDIA and WireGuard/DNAT stages from `aws-innovate/AISuperPlane` at
`5d543c952493f0765133b92e93301b0b24d028ee`, specifically
`poc/eks-hybrid-skypilot/03-skypilot-gpu-node.yaml` and
`poc/eks-hybrid-skypilot/08-setup-wireguard.sh`.

The original issue agent remains the sequencer. These scripts operate on an
already provisioned, exactly identified GPU node and one existing gateway. They
do not launch capacity, create IAM roles or gateways, install cluster-wide CNI,
delete NotReady nodes, approve unrelated CSRs or implement another dispatch path.
Source availability does not establish live Nebius execution support in ADP's
currently AWS-only execution API.

## Establish the actual targets first

Use the approved capacity operation and existing credential broker to verify the
provider instance, public SSH endpoint, GPU count and original ownership. Use the
registered EKS connection to read the actual cluster region, endpoint and
`remoteNetworkConfig.remoteNodeNetworks`. Record the selected existing WireGuard
gateway's instance ID, ENI ID/MAC, VPC CIDR, public endpoint and assigned private
IP. Names alone are insufficient: previous attempts can leave multiple gateways
with the same Name. Select one exact instance; never create another implicitly.

Each GPU node needs a **distinct gateway VPC private IP** for kubelet DNAT.
Confirm it is assigned to the selected ENI and unused by another node/peer. An
additional node may need an explicitly approved secondary ENI IP; these scripts
do not make that AWS allocation. The gateway must already have `wg0`, IP
forwarding and the required approved security groups. Read its WireGuard public
key with `wg show wg0 public-key`, never its private key.

The GPU image needs its installed NVIDIA driver/toolkit, WireGuard tools, and a
pinned `/usr/local/bin/nodeadm` with `nodeadm install <EKS-version>
--credential-provider ssm` already completed. Use the reviewed SkyPilot task's
setup for that preparation. Do not download `latest` or choose another AMI in
these join scripts. Verify the actual nodeadm SHA256 before admitting the join.
The EKS cluster's Cilium and NVIDIA device plugin must already be installed.

## Run the same stages on one node

All inputs are JSON on stdin. Stage files belong in private storage with mode
0600. Transfer node script input over the recorded node's authenticated SSH
connection. Do not place activation codes in a SkyPilot task, environment, process
arguments, SSM command body or issue comment.

The following transport runs the installed script on the exact node without
putting its private JSON in argv. The SSH configuration must come from the
original provisioned allocation, including its verified host key:

```sh
python3 - "$SCRIPT_PATH" "$PRIVATE_INPUT" "$PRIVATE_SSH_CONFIG" "$EXACT_NODE" <<'PY'
from pathlib import Path
import shlex
import subprocess
import sys
script, private_input, ssh_config, node = sys.argv[1:]
command = 'sudo -n python3 -c ' + shlex.quote(Path(script).read_text())
with open(private_input, 'rb') as source:
    subprocess.run(['ssh', '-F', ssh_config, '-o', 'BatchMode=yes',
                    '-o', 'StrictHostKeyChecking=yes', node, command],
                   stdin=source, check=True)
PY
```

1. Run `hybrid_node.py` with `action: join`. Required fields are `operation_id`,
   `cluster_name`, `region`, `activation_id`, private `activation_code`,
   `nodeadm_sha256`, `expected_gpus`, `gateway_node_ip`, `gateway_vpc_cidr`,
   `eks_remote_node_cidrs`, `network_mode: wireguard-dnat`, and the explicit
   `nodeadm_validation_skips` below. The script uses a private memory file for
   NodeConfig, records the original join attempt and returns the managed-node ID.
   It sets NVIDIA as containerd's default runtime, correcting the upstream
   `--set-as-default=false` failure. Before registering, it prepares Fabric Manager
   on NVSwitch hosts using the exact running driver version (Ubuntu 22.04/24.04
   amd64), then initializes CUDA and allocates/clears device memory on every GPU.
   It waits up to two minutes for CUDA initialization after service preparation.
   A failed probe reports its CUDA error before model downloads or node registration;
   package installation alone is never reported as GPU readiness. It does not reset
   GPUs or reboot an instance. A pre-existing SSM identity is not registered
   again; inspect the original join before deciding its next step.
2. Run `hybrid_wireguard.py` on the GPU node with `role: node`, `action: add`,
   the same `operation_id`, `gateway_vpc_ip`, `gateway_vpc_cidr`,
   `node_tunnel_ip`, `gateway_tunnel_ip`, `gateway_endpoint`, `port`,
   `gateway_public_key` and explicit `allowed_cidrs`. Keep only the intended
   tunnel, EKS VPC and service ranges; overlapping provider-local routes are
   refused. Retain the returned **public** node key.
3. Run that same network script on the exact gateway, using its existing SSM or
   private SSH access. Input is `role: gateway`, `action: add`, `operation_id`,
   `gateway_vpc_ip`, `gateway_vpc_cidr`, `node_tunnel_ip`, `node_public_key` and
   the selected `gateway_eni_mac`. This input contains no private key or activation
   code. The script adds one peer and exact kubelet DNAT/SNAT rules. Existing IP
   mappings, foreign peers and changed operation bindings are refused.
4. Run `hybrid_node.py` with `action: finalize`, the original public join fields,
   its returned `managed_node_id` and `region`. No activation code is needed.
   It requires the dummy VPC address to exist and updates
   `/etc/eks/kubelet/environment` / `NODEADM_KUBELET_ARGS`, preserving other flags.
   The old kubeadm file was the wrong target.

## Intentional nodeadm compatibility options

The proven upstream DNAT topology advertised an ENI's VPC IP on the external
node. That IP can lie outside EKS's remote-node CIDRs; selecting
`node-ip-validation` explicitly permits this topology. The script checks that
the address belongs to the selected gateway VPC and compares the actual supplied
remote CIDRs before explaining this exception. It cannot authenticate a supplied
AWS inventory itself: the original agent must obtain those facts through the
registered connection first.

The upstream Nebius image also required `cni-validation` while WireGuard/Cilium
connectivity was being established. For that recorded topology use:

```json
{"nodeadm_validation_skips":["node-ip-validation","cni-validation"]}
```

These are explicit installation compatibility selections, not evidence that
networking works. No other nodeadm checks can be skipped by these scripts.
Retain the original cluster authentication and SSM role checks. Validate the
actual tunnel routes, CNI/GPU readiness and kubelet reachability below.

## Verify and clean up the original allocation

Run the network script with `action: verify` on both hosts using the same public
fields. It requires a recent handshake with the exact public key and a route via
`wg0`; the gateway also opens a TCP connection to that node's kubelet. A tunnel
check is not a successful Kubernetes logs/exec check.

Read the exact returned managed Node from the registered EKS cluster and retain
its UID. Verify Ready, the advertised gateway IP, the expected GPU resource count
and the original allocation ownership. Inspect only that node's pending
`kubernetes.io/kubelet-serving` CSR: verify the authenticated node username,
subject and SANs against the actual node before approving that exact CSR. Never
approve every pending CSR. Then run the approved CUDA workload on that node,
require actual completion, and test logs/exec through the EKS API.

After the original workloads and provider allocation are confirmed removed, run
the gateway script with `action: remove` and the **same** original public binding.
It removes only that peer, exact NAT rules and a local secondary address added by
this operation; it preserves the shared gateway, interface and other peers. The
owner separately releases an operation-created AWS secondary IP, SSM activation
and managed registration using their recorded identities. Node UID cleanup stays
with the original agent's existing Kubernetes path.

Gateway peer/NAT changes follow the upstream runtime pattern. Reapply the same
recorded `add` operation after a gateway restart and reverify; this port adds no
gateway daemon or automatic repair service. It does not promise uninterrupted
operation across gateway reboot. Preserve its small local operation record for
safe repeat/removal, especially after an uncertain command response.
