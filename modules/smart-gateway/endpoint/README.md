# Smart gateway endpoint

This module defines a single-GPU pool, a `von` HTTP server, and a reconciler for admitted Smart Endpoint operations. The `von` Deployment starts with zero replicas; the worker scales it to one only after an admitted enable operation, and back to zero after disable. It records success after readiness, retries uncertain outcomes under a 60-second lease, and stops retrying after three claims. Admission remains the gateway API's responsibility.

`Dockerfile.gpu` installs the CUDA-compatible PyTorch wheel using `requirements.gpu.txt` and downloads the `wfzyx/von` weights into the image with the Hugging Face Hub `hf download` command. Build from this module directory with `docker build --build-arg TORCH_BACKEND=default -f Dockerfile.gpu .`; push the resulting image to the `smart-gateway-von` ECR repository before replacing the Deployment image placeholder. The Service listens on port 8000 in the `smart-gateway` namespace.

The same build step runs `patch_fp16_autocast.py` against the installed `von` package: Von's own `_get_model` loads and keeps weights in fp32, which leaves most of a Tensor Core GPU's matmul throughput unused for an encoder-only forward pass. The patch wraps the loaded model's `forward` in `torch.autocast("cuda", dtype=torch.float16)` on CUDA devices only (a no-op on CPU/MPS/OpenVINO). Measured on a Tesla T4 against the real weights with a realistic ~700-token packed request, this cut the median forward pass from ~156ms to ~51ms with the same predicted choice and a <0.02 shift in the raw logits -- standard mixed-precision inference, not a change in what Von decides. It patches the installed source at build time rather than via a runtime `sitecustomize.py`, because the OpenTelemetry Python auto-instrumentation this pod's EKS mutating webhook injects also claims a `PYTHONPATH` entry ahead of site-packages, and Python only imports one module named `sitecustomize`.

The push-to-main `Smart Endpoint Deploy` job applies Terraform using its own persistent state, builds both images in CodeBuild, resolves their ECR digests, and applies the namespaced manifests. It reads the existing platform's private network settings and creates an IAM role that only the reconciler service account can assume to connect as the existing gateway database user; it does not create a validation service. The worker runs in `adp-gateway` to reuse gateway database configuration, with a named `von`-only Role in `smart-gateway`. That Role also grants read-only access to the `von` Deployment because the readiness poll uses the Kubernetes Deployment API, not just the scale API. Deployment requires the configured gateway deployment role and the existing cluster, state bucket, and gateway configuration. Merging code does not prove a live enable/disable cycle; that is verified by the separate end-to-end node.

## Retirement before a platform reset

Smart Endpoint has a separate Terraform owner. Disable the endpoint through its
normal control and wait for its GPU nodes and NodeClaims to disappear before
retirement. Hold deployment/build dispatch through the operation. Use the original
private Terraform inputs and a kubeconfig for the state-owned management cluster;
the operator needs the deployment tools plus Python `PyYAML`.

```bash
platform/scripts/undeploy.sh --aws-profile customer --smart-endpoint \
  --account 000000000220 --region us-east-1 --environment dev \
  --variables /private/smart-endpoint.tfvars.json \
  --kubeconfig /private/target.kubeconfig --output-dir /private/smart-endpoint-retirement
```

This prepares a private delete-only plan using the original
`<environment>/modules/smart-gateway-endpoint/terraform.tfstate` backend. Review
the plan, source/input hashes, exact runtime UIDs and retained gateway snapshot.
Rerun the same command with `--apply` for the approved operation. The helper
deletes the reconciler before von, binds every runtime delete to its current UID
and resourceVersion, retires the known namespace objects, and empties only the
repositories selected by the reviewed Terraform plan. It then applies that plan
and verifies the original state is empty and the gateway configuration survived.
Run normal gateway health checks afterward.

Unknown namespace content, image/role consumers, other clusters, active builds,
GPU capacity, changed source/identities or non-delete Terraform actions stop the
operation. Node finalizers and the shared gateway namespace are preserved. Core
teardown refuses to remove the gateway or EKS while this owner still has resources.
Keep the private proposal and original state after interruption: if Terraform
changed the state serial, prepare a fresh proposal before retrying. No state
discard, replacement backend or resource import is part of retirement.

PR checks validate Terraform and manifest syntax and run mocked operation-store and Kubernetes tests. The dependency-resolution test needs package-index access but does not download CUDA wheels or model weights. Neither PR check applies infrastructure or builds the GPU image.
