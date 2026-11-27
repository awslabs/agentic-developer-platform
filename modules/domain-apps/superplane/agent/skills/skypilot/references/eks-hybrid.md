# EKS placement handoff

Source topology: `aws-innovate/AISuperPlane` at
`5d543c952493f0765133b92e93301b0b24d028ee`:

- `poc/eks-hybrid-skypilot/onboard-node.sh`: orchestrates launch and join.
- `infra/hybrid-node-prereqs/`: SSM/EKS access, Cilium, NVIDIA device plugin,
  WireGuard gateway and cluster configuration.
- `poc/eks-hybrid-skypilot/08-setup-wireguard.sh`: connects hybrid peers and
  forwards EKS-to-kubelet traffic through the gateway.

The nodeadm/NVIDIA and existing-gateway WireGuard stages are now ported into the
bundled [hybrid node scripts](hybrid-node-scripts.md). They run on one independently
verified owned node and one explicit existing gateway under the original agent.
They do not create capacity, provide a Nebius execution profile, or establish live
acceptance. Do not fetch and execute the old orchestration script: it creates a
gateway and performs broad node/CSR cleanup. Preview still validates the selected
installed execution profile against the registered target.

## Allocation to workload

1. Bind the issue/run to the existing workload EKS target and its region. The
   ADP management cluster's region is not the placement reference.
2. Keep every user-approved AWS region and Spot constraint on each SkyPilot
   alternative. SkyPilot chooses the machine; the executor must check the
   actual placement against the authorized region and spending envelope.
3. For EC2 in the workload EKS region use native EKS joining. For EC2 in another
   approved region use the selected SSM/nodeadm hybrid join path, if that path is
   installed and authorized. Do not activate hybrid joining for every AWS node.
4. Deliver hybrid activation material only through the installed private channel;
   the bundled node script accepts it on authenticated SSH stdin and gives
   nodeadm a private memory file. For native issue-agent execution, the original
   agent checks the exact launched node and workload and verifies cleanup using
   the registered connection. Task JSON, handoff, process arguments and issue
   logs must not contain activation codes or keys.

Use the workload runtime and retain/cleanup intent recorded in the issue. A
SkyPilot capacity hold process ending does not terminate Kubernetes workloads
or prove provider cleanup. Shared gateways/routes and pre-existing capacity have
separate ownership from newly acquired machines. After uncertain replies, recover
the original resource identities before any retry or deletion.

The ADP execution API records SkyPilot launch/status/down for AWS-native EKS;
the original issue agent sequences the approved workload and cleanup. Cross-region
hybrid integration needs its own installed network/bootstrap path and workload
evidence. This planning reference does
not claim those capabilities are installed or have been validated live.
