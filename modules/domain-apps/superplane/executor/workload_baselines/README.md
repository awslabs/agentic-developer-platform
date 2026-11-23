# Original Nebius workload checks

These finite GPU Jobs exercise the workloads from AISuperPlane issues
[#44](https://github.com/aws-innovate/AISuperPlane/issues/44),
[#46](https://github.com/aws-innovate/AISuperPlane/issues/46) and
[#57](https://github.com/aws-innovate/AISuperPlane/issues/57) through the existing
registered workspace execution path. Unit tests validate fixtures and evidence
checks; they do not establish that provisioning or the live workload succeeded.

The PyTorch image digest in `nebius.py` resolves NVIDIA's original
`24.07-py3` tag. The vLLM digest resolves `v0.18.0`, the version reported by the
successful original inference run. The Qwen model name matches that run; its
revision is a newly resolved immutable checkpoint because the original issue
did not pin a revision. Both image digests and the model revision are explicit
constants in the fixture source.

## Prepare one approved run

From the Superplane module directory, produce a workload and sizing suggestions:

```sh
python executor/workload_baselines/nebius.py --case gpu > baseline.json
python -c 'import json; print(json.dumps(json.load(open("baseline.json"))["workload"]))' > approved-workload.json
```

Select `gpu`, `qwen` or `nccl`. Use the full workload object with the existing
[profile renderer](../../installation/NEBIUS-PROFILE.md), the private registered
base profile, selected Nebius connection and observed hybrid configuration.
Review the resulting preview and dispatch through the existing approved Job
path. Record the operation, allocation and Job UID, and persist the actual
owned Node name-to-UID mapping when nodes join. Do not select nodes merely by
their creation time or labels.

| Case | Nodes | Provider memory minimum per node | Job memory | Suggested runtime |
| --- | --- | --- | --- | --- |
| GPU | 1 H100 | 64 GiB | 16 GiB | 2400 seconds |
| Qwen | 1 H100 | 200 GiB | 128 GiB | 3600 seconds |
| NCCL | 2 H100 | 64 GiB | 16 GiB each | 2400 seconds |

All cases recommend 16 vCPUs and a 200 GiB disk per node. NCCL requires
`batch_parallelism=2`. Suggestions do not authorize spending: use the current
run's approved budget and deadline. Release each allocation through its existing
cleanup path before the next run if provider quota cannot accommodate both.

Before dispatch, verify the current driver works with the pinned image, image
and model download egress and disk capacity, and the configured 16 GiB memory
`emptyDir` mounted at `/dev/shm`. Qwen previously exhausted a 64 GiB limit and
needed several minutes of warmup. Each hybrid node needs a distinct existing
gateway secondary VPC IP assigned to the exact configured ENI. NCCL also needs
Pod-to-Pod TCP reachability, including rank zero's port 29500. These fixtures use
the existing Pod network, without a Service or training operator.

## GPU result

Wait for the original Job's Pod to succeed. Fetch its current Node, compare it
to the persisted owned Node UID, and call
`owned_pods(job, pods, nodes, expected_node_uids, count=1, succeeded=True)`.
Pass the exact Pod's logs to `verify_gpu(log)`. The workload itself verifies one
H100, GPU memory and actual CUDA matrix multiplication; its single
`ADP_GPU_RESULT` must report a sum of 4096.

## Qwen inference result

Use `owned_pods(..., count=1)` to validate the running original Pod and node.
Inspect `/tmp/vllm.log` inside that Pod while the server warms up. When its
loopback `/v1/models` endpoint responds, execute the argv returned by
`qwen_probe_command()` inside that same Pod through the existing exec transport.
The reviewed probe makes real model-list, chat and automatic calculator
tool-call requests. Preserve its complete `ADP_QWEN_RESULT` JSON, including
responses, in the private run receipt.

Only a successful probe creates `/tmp/adp-model-verification.ok`. The bounded
Job then stops its own server and completes. Confirm Job/Pod success and owned
Node UID again. A model-ready message alone is not a passing inference test.
The probe uses no public service endpoint or credentials.

## Two-node NCCL result

Fetch the original Job, its exact two controller-owned indexed Pods, and current
Node objects. With `PYTHONPATH=executor`, use the helpers below:

```python
from workload_baselines.nebius import rendezvous, rendezvous_command, verify_nccl

payload = rendezvous(job, pods, nodes_by_name, persisted_node_uids)
argv = rendezvous_command(payload)
# Execute argv in each exact original Pod using the existing exec transport.
# Collect fresh Job/Pod/Node objects and logs keyed by those original Pod UIDs.
results = verify_nccl(job, pods, nodes_by_name, persisted_node_uids, logs_by_pod_uid)
```

Publish the identical rendezvous payload to both Pods within their ten-minute
wait. The helper validates Job ownership, completion indexes, Ready state,
advertised GPUs and distinct owned Node UIDs before generating the payload.
Each rank checks its own actual Pod IP, starts NCCL, and performs a CUDA
all-reduce over a 1024-by-1024 tensor. Preserve both `ADP_NCCL_RESULT` records.
Final verification requires successful original Pods on two distinct owned
nodes and actual rank 0/rank 1 results with sum 1048576 each.

Keep exact Job/Pod/Node and provider resource IDs in private receipts. Finish
through the allocation's existing cleanup path and verify provider absence;
successful workload logs alone do not prove resources were released.
