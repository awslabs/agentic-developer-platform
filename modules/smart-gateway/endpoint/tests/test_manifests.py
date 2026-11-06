from pathlib import Path
import subprocess
import sys

import hcl2
import yaml


MODULE = Path(__file__).resolve().parents[1]
WORKFLOW = MODULE.parents[2] / ".github/workflows/smart-endpoint.yml"


def terraform_manifest(name):
    with (MODULE / "infra/node-pool.tf").open() as source:
        resources = hcl2.load(source)["resource"]
    return next(
        resource["kubernetes_manifest"][name]["manifest"]
        for resource in resources
        if name in resource["kubernetes_manifest"]
    )


def gpu_pool_is_bounded(manifest):
    return manifest["spec"]["limits"] == {"nvidia.com/gpu": "1"}


def k8s_manifest(name):
    return yaml.safe_load((MODULE / "k8s" / name).read_text())


def test_image_bakes_weights_and_starts_cuda_serve():
    image = (MODULE / "Dockerfile.gpu").read_text()
    assert "ARG TORCH_BACKEND=default" in image
    assert 'test "${TORCH_BACKEND}" = default' in image
    assert "COPY requirements.gpu.txt /tmp/requirements.gpu.txt" in image
    assert "uv pip install --system --requirement /tmp/requirements.gpu.txt" in image
    assert "hf download wfzyx/von --local-dir /data/huggingface" in image
    assert "HF_HOME=/data/huggingface" in image
    assert "VON_CHECKPOINT_DIR=/data/huggingface" in image
    assert 'ENTRYPOINT ["von", "serve"]' in image
    assert 'CMD ["--host", "0.0.0.0", "--port", "8000"]' in image


def test_image_dependencies_resolve_for_python312_linux_amd64(tmp_path):
    result = subprocess.run(
        [
            sys.executable, "-m", "uv", "pip", "compile",
            str(MODULE / "requirements.gpu.txt"),
            "--python-version", "3.12",
            "--python-platform", "x86_64-manylinux_2_28",
            "--output-file", str(tmp_path / "requirements.txt"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_workflow_runs_static_and_test_checks_on_module_changes():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert workflow["name"] == "Smart Endpoint"
    for event in ("pull_request", "push"):
        assert "modules/smart-gateway/**" in workflow["on"][event]["paths"]
        assert ".github/workflows/smart-endpoint.yml" in workflow["on"][event]["paths"]
    assert workflow["on"]["push"]["branches"] == ["main"]
    jobs = workflow["jobs"]
    assert jobs["static"]["name"] == "Smart Endpoint Static"
    assert jobs["test"]["name"] == "Smart Endpoint Test"
    static = "\n".join(step.get("run", "") for step in jobs["static"]["steps"])
    test = "\n".join(step.get("run", "") for step in jobs["test"]["steps"])
    for command in ("terraform fmt -check", "terraform init -backend=false", "terraform validate", "yaml.safe_load"):
        assert command in static
    assert "pytest modules/smart-gateway/endpoint/tests" in test


def test_gpu_pool_has_exact_limit_and_idle_consolidation():
    node_class = terraform_manifest("von_node_class")
    pool = terraform_manifest("von_node_pool")
    assert node_class["metadata"]["name"] == "smart-gateway-von-gpu"
    assert pool["metadata"]["name"] == node_class["metadata"]["name"]
    assert gpu_pool_is_bounded(pool)
    assert pool["spec"]["disruption"] == {
        "consolidationPolicy": "WhenEmpty", "consolidateAfter": "60s"
    }
    template = pool["spec"]["template"]["spec"]
    assert template["nodeClassRef"] == {
        "group": "eks.amazonaws.com", "kind": "NodeClass", "name": "smart-gateway-von-gpu"
    }
    assert template["taints"] == [
        {"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"}
    ]
    requirements = {item["key"]: item["values"] for item in template["requirements"]}
    assert requirements["node.kubernetes.io/instance-type"] == ["g5.xlarge"]


def test_gpu_pool_rejects_more_than_one_gpu():
    pool = terraform_manifest("von_node_pool")
    for limits in ({"nvidia.com/gpu": "2"}, {}):
        pool["spec"]["limits"] = limits
        assert not gpu_pool_is_bounded(pool)


def test_von_is_disabled_and_served_only_on_the_gpu_port():
    namespace = k8s_manifest("namespace.yaml")
    deployment = k8s_manifest("von-deployment.yaml")
    service = k8s_manifest("von-service.yaml")
    assert namespace["metadata"]["name"] == "smart-gateway"
    assert deployment["metadata"]["name"] == "von"
    assert deployment["metadata"]["namespace"] == namespace["metadata"]["name"]
    assert deployment["spec"]["replicas"] == 0
    pod = deployment["spec"]["template"]["spec"]
    assert pod["tolerations"] == [{
        "key": "nvidia.com/gpu", "operator": "Equal", "value": "present", "effect": "NoSchedule"
    }]
    container = pod["containers"][0]
    assert container["image"] == "REPLACE_WITH_SMART_GATEWAY_VON_IMAGE"
    assert container["resources"]["limits"] == {"nvidia.com/gpu": 1}
    assert container["resources"]["requests"] == {"nvidia.com/gpu": 1}
    assert container["ports"] == [{"containerPort": 8000}]
    assert service["metadata"]["name"] == "von"
    assert service["metadata"]["namespace"] == namespace["metadata"]["name"]
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["selector"] == deployment["spec"]["selector"]["matchLabels"]
    assert service["spec"]["ports"] == [{"port": 8000, "targetPort": 8000}]


def test_von_disables_privilege_escalation():
    deployment = k8s_manifest("von-deployment.yaml")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
