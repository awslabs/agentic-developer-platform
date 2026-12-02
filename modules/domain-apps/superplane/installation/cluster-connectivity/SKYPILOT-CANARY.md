# Bounded AWS Spot GPU canary

`skypilot-spot-canary.py` tests the installed SkyPilot service directly. It does
not prove ADP task admission or workspace execution. Use the registered ADP batch
path for that final integration check.

The selected account, network, provider role, EKS node profile/access entry and
registered NVIDIA device-plugin DaemonSet must already be installed. The script
creates one `g4dn.xlarge` Spot instance in one explicit availability zone, joins
it to the selected existing EKS cluster, verifies the device-plugin owner UID,
runs a pinned CUDA vector-add image and cleans up its allocation.

Use a private JSON file with these fields:

| Fields | Meaning |
| --- | --- |
| `capacity_id` | Fresh `sp-` followed by 32 lowercase hexadecimal characters; retain it for reconciliation. |
| `management_kubeconfig`, `target_kubeconfig` | Existing authorized operator kubeconfig paths; no credentials in this JSON. |
| `account_id`, `region`, `zone`, `cluster_name`, `namespace` | Exact selected AWS/EKS target. |
| `operator_role_arn`, `provider_role_arn` | Existing scoped operator and installed SkyPilot IRSA role. |
| `image_id`, `instance_type` | Approved EKS NVIDIA AL2023 image and `g4dn.xlarge`. |
| `vpc_id`, `vpc_name`, `subnet_ids` | Selected VPC and approved subnet IDs matching the explicit zone. |
| `security_group_id`, `security_group_name`, `instance_profile` | Existing allocation security group and EKS node instance profile. |
| `device_plugin_name`, `device_plugin_uid` | Actual installed DaemonSet identity in `kube-system`. |
| `disk_gb`, `max_minutes`, `max_usd` | Root disk at most 100 GiB, runtime at most 60 minutes, budget at most USD 10. |

Run the preflight first, then add `--launch` for the real test:

```bash
python3 modules/domain-apps/superplane/installation/cluster-connectivity/skypilot-spot-canary.py \
  --config /private/canary-input.json \
  --evidence /private/canary-evidence

python3 modules/domain-apps/superplane/installation/cluster-connectivity/skypilot-spot-canary.py \
  --config /private/canary-input.json \
  --evidence /private/canary-evidence \
  --launch
```

The budget check compares current Spot pricing for the requested duration plus a
USD 1 buffer with `max_usd`; it is an estimate, not an AWS billing hard cap.

Preflight verifies the actual backend identity and runs SkyPilot's real AWS
compute check; it never writes an invented enabled-cloud result. Launch uses the
authenticated proxy and its returned request UUID. AWS networking, Spot status,
node provider identity, GPU advertisement and workload output are checked
independently.

Evidence remains private and includes request handles, exact EC2/Kubernetes
identities, workload output and cleanup inventory. A recorded launch attempt is
never replayed automatically. Cleanup first reconciles the original launch,
then requests SkyPilot teardown. An exact-instance termination fallback, and
bounded forced termination for a stuck disposable canary, protect the spend
limit. Inspect the final cleanup receipt before starting another allocation.
