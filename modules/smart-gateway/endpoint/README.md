# Smart gateway endpoint

This module defines a single-GPU pool and a `von` HTTP server for the smart gateway. It does not provision or enable anything by itself. Applying the Terraform requires existing EKS networking and a node IAM role; publishing the image and applying Kubernetes manifests belong to a later delivery node. The Deployment starts with zero replicas, so it requests no GPU until an operator enables it.

`Dockerfile.gpu` installs the CUDA-compatible PyTorch wheel using `requirements.gpu.txt` and downloads the `wfzyx/von` weights into the image with the Hugging Face Hub `hf download` command. Build from this module directory with `docker build --build-arg TORCH_BACKEND=default -f Dockerfile.gpu .`; push the resulting image to the `smart-gateway-von` ECR repository before replacing the Deployment image placeholder. The Service listens on port 8000 in the `smart-gateway` namespace.

CI checks Terraform formatting and validation, parses the Kubernetes YAML, and runs the module manifest tests. It also resolves the image requirements for Python 3.12 on Linux AMD64 using the image's pinned `uv` version; this requires package-index access but does not download the CUDA wheels or model weights. No CI job applies infrastructure or builds the multi-gigabyte image.
