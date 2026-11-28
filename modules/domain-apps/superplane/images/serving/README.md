# Reusable model serving runtime

This image adds workspace token authentication to the upstream vLLM server.
Model names, replica counts, GPU requirements and context length come from each
reviewed request. There is no model-specific code or model download at build time.

Build through `releases/build-image.sh superplane-serving`, with the usual source
and registry inputs, `SOURCE_PATH=images/serving`,
`ECR_REPO=adp-superplane-executor`, and `VLLM_BASE_IMAGE` set to an upstream vLLM
image **by digest**. The existing executor repository stores workload runtime
images under distinct `serving-<source>-<base>` tags; no additional release
pipeline or repository is needed. Select the published digest in the workspace
profile. Cross-account nodes use the existing `infra/artifact-pull-access` module
with `repository_name=adp-superplane-executor` and their actual node IAM role.

The build checks the actual vLLM frontend, authentication and nonroot cache
permissions before publication. To check model architecture support as well, run
`python3 images/serving/verify_container.py IMAGE --architecture ARCHITECTURE`
from the module directory. This runs without GPUs or model downloads; CUDA and
inference must still be checked on the selected nodes.

An installed registered serving profile may opt into `serving_runtime: vllm`.
Its node roster is available network capacity. The request selects a node count
within that roster, and its model options generate argv for `/opt/adp-serving/serve.py`.
The profile retains the provider connection, region/purchase policy, image,
per-node resources, authentication Secret, and workspace limits. Existing exact
profiles retain their previous behavior. Catalog results identify reusable
profiles with `request_configurable: true` and `max_node_count`.

Hybrid node entries may select a `gateway_interface` containing `eni_id` and
`eni_mac` when their address belongs to another interface on the same gateway.
The API verifies each interface, attachment and address before execution. The
node and gateway scripts keep their existing input format. Registered capacity
supports up to eight nodes within the existing execution-request envelope;
the installed roster may be smaller. Larger allocations need an execution
envelope extension, not model-specific provisioning code.

Create the named workspace authentication Secret through the existing installation
operator, using private input. Its `token` must contain at least 32 bytes. It is
mounted as a file; it is never included in request argv or issue text. The runtime
middleware authenticates every HTTP route, including streaming responses, using
`X-Superplane-Token`, and maps the platform's `/healthz` probe to vLLM's `/health`.
The workload stays behind a ClusterIP Service. Use the workspace's established
private connectivity for management-cluster callers.

A multi-replica request emits its actual replica count and uses Recreate updates
to avoid requesting unplanned surge GPUs. Kubernetes schedules using the approved
allocation selector and actual GPU requests. A four-node allocation with one GPU
per node and four one-GPU replicas therefore requires four distinct nodes.
Readiness checks every original Pod and its provider-backed placement; one healthy
replica cannot establish readiness for the entire deployment. Runtime/model
compatibility and live inference still need verification before declaring success.

## Strands decision runtime

Select `SERVING_RUNTIME=strands-decider` and a qualified CUDA/PyTorch
`STRANDS_BASE_IMAGE` by digest in the same build command. `Dockerfile.strands`
installs the pinned upstream Strands source; the published image digest locks
its resolved dependencies. It uses the same repository, token authentication,
nonroot identity and health probe as the vLLM variant. The build checks installed
Gemma 4 imports and the real decision frontend without downloading weights.

Install a separate registered profile with `serving_runtime: strands-decider`
and that image digest. Requests select `serving_framework: strands-decider`,
the model, replica count and context length. This runtime supports fp16/bf16
and one GPU per replica; each model must fit that GPU. The adapter uses the
upstream bounded default of one GPU evaluation at a time per replica. HTTP
requests may queue; client concurrency does not imply concurrent GPU forwards.

The profile owner can set `plan.workload.max_concurrency` to a positive integer
on a configurable Strands profile. The renderer carries it into the reviewed
server argv as `--max-concurrency`; omission preserves the default. The client
request schema stays unchanged. Other configurable runtimes reject this setting.
Higher concurrency allows overlapping evaluations but does not add batching or
guarantee lower latency. Measure latency and GPU memory on the selected hardware.

Clients use `POST /v1/systemone` with Strands state/questions payloads, not chat
completions. Benchmark the actual decision responses and queueing latency on
the selected hardware. Native launch, budget, networking and teardown paths
are unchanged. The general Superplane agent remains independent of workload type.
