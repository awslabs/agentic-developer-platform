# Repeatable registered Nebius profile

`nebius_profile.py` renders one installed profile from the original registered EKS
profile. It preserves its AWS account, namespace, certificate and credential
binding; it does not register another cluster, configure networking or launch
anything. Run with the existing executor/contracts Python environment.

```sh
python installation/nebius_profile.py \
  --base-profile-json registered-profile.json \
  --compute-connection-json selected-nebius-connection.json \
  --hybrid-json approved-hybrid.json --workload-json approved-workload.json \
  --region eu-north1 --nodes 2 --batch-parallelism 2 \
  --cpus 16 --memory-gb 200 --disk-gb 200 --no-spot \
  --max-runtime-seconds 3600 --max-cost-usd 15 > reviewed-profile.json
```

The example runtime/budget are policy inputs, not permission to spend. Set the
values authorized for the current run. Install the result through the existing
profile renderer/installation path, review the exact preview and retain its
approval before dispatch. One-node GPU/Qwen scenarios omit `--batch-parallelism`
and use `--nodes 1`. Multiple workspaces can render separate profiles without
changing code. Respect the installation's current profile-selection rules.

`selected-nebius-connection.json` contains `credential_id`, `tenant_id`, and
`project_id`, optionally `provider: nebius`. These are public references, never
a private key or credential body. The current original issue must independently
pass the credential owner's live Gateway consent check.

The hybrid JSON has this structure. Replace every placeholder from current
provider observations before installation; the renderer rejects invalid values.

```json
{
  "version": 1,
  "role_arn": "<exact existing SSM hybrid node role ARN>",
  "role_id": "<current IAM RoleId>",
  "trust_sha256": "<SHA256 of compact sorted AssumeRolePolicyDocument JSON>",
  "nodeadm_version": "v1.0.20",
  "nodeadm_sha256": "d5f50ab0363aa93488807c53e64c122cce31679370356fd78d614dc123f84023",
  "kubernetes_version": "<current target EKS version>",
  "wireguard_version": "1.0.20210914-1ubuntu2",
  "nvidia_toolkit_version": "1.20.2-1",
  "gateway": {
    "instance_id": "<exact existing gateway instance>",
    "eni_id": "<exact gateway ENI>",
    "eni_mac": "<gateway ENI MAC>",
    "vpc_cidr": "192.0.2.0/24",
    "endpoint": "198.51.100.10",
    "public_key": "<current wg0 public key>",
    "tunnel_ip": "10.250.0.1",
    "port": 51820
  },
  "nodes": [
    {"gateway_vpc_ip": "192.0.2.11", "node_tunnel_ip": "10.250.0.2"},
    {"gateway_vpc_ip": "192.0.2.12", "node_tunnel_ip": "10.250.0.3"}
  ],
  "allowed_cidrs": ["192.0.2.0/24", "10.250.0.1/32"],
  "eks_remote_node_cidrs": ["<current EKS remote node CIDR>"],
  "nodeadm_validation_skips": ["node-ip-validation", "cni-validation"]
}
```

Example addresses are fictional. All advertised gateway IPs must already be
assigned to the exact ENI; one distinct binding is required per physical node.
The runtime never assigns or removes EC2 secondary IPs. Choose WireGuard routes
that cover the intended EKS/gateway traffic without intercepting the Nebius
private network. The two nodeadm exceptions are explicit for the upstream DNAT
hybrid topology; they do not grant Kubernetes CSR approval.

The nodeadm pin above was read from the official immutable release URL. The
WireGuard package version is Ubuntu Jammy's published package; verify that the
selected SkyPilot GPU image uses that distribution before running. NVIDIA
packages are installed at the explicit selected version from its signed stable
repository, using the reviewed pinned repository key. This installer requires
pre-existing GPU drivers and verifies `nvidia-smi`; it does not invent an AMI or
silently substitute another provider/image when setup fails.

The returned Job is bounded by the original operation deadline. Indexed jobs
have required pod anti-affinity across hostnames and consume namespace quota for
each parallel GPU request. The original agent supplies the two owned Pod IPs to
the approved NCCL runner using exact-Pod exec; no extra operator or Service is
needed. Keep the first allocation cleaned up before starting a two-node run when
provider quota permits only two concurrent instances.
