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


def test_image_patches_cuda_forward_to_fp16_autocast():
    """Von's _get_model keeps weights in fp32; this wraps the loaded model's
    forward in fp16 autocast on CUDA, cutting GPU latency roughly 3x with no
    change to the predicted choice (measured against the real weights -- see
    README.md). Patched at build time, not via a runtime sitecustomize.py,
    because the OTel Python auto-instrumentation this pod's mutating webhook
    injects also claims a PYTHONPATH entry ahead of site-packages.
    """
    image = (MODULE / "Dockerfile.gpu").read_text()
    assert "COPY patch_fp16_autocast.py /tmp/patch_fp16_autocast.py" in image
    # Must run after the install (needs the installed package on disk) and
    # before anything that uses the model (there is nothing else here yet,
    # but order still matters for future edits).
    install_idx = image.index("uv pip install --system --requirement /tmp/requirements.gpu.txt")
    patch_idx = image.index("python3 /tmp/patch_fp16_autocast.py")
    assert install_idx < patch_idx

    patch = (MODULE / "patch_fp16_autocast.py").read_text()
    assert "von/backends/option_marker_backend.py" in patch
    assert 'ANCHOR = "                model = model.to(self.device).eval()\\n"' in patch
    assert "torch.autocast" in patch
    assert "torch.float16" in patch
    assert "self.device" in patch and "== " in patch and "cuda" in patch
    # Fails the build loudly rather than silently shipping an unpatched image
    # if a future von-sdk upgrade changes this anchor line.
    assert "occurrences != 1" in patch
    assert "raise SystemExit" in patch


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
    # Widened for capacity resilience (#9718): von has no node-level GPU-architecture
    # requirement, so it is portable across these single-GPU families and both markets.
    assert requirements["node.kubernetes.io/instance-type"] == [
        "g5.xlarge", "g5.2xlarge", "g4dn.xlarge", "g6.xlarge"
    ]
    assert requirements["karpenter.sh/capacity-type"] == ["on-demand", "spot"]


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
    # #9707, #9718-readiness: "ready 1/1" must mean the classifier answers, not
    # just that uvicorn is bound to the port -- von's own GET /health returns
    # "ok" before the model is ever loaded, since VonEngine.get_instance() is
    # lazy. Both probes must run a real POST /v1/systemone classification
    # request, not a bare TCP/health check.
    for probe_name in ("startupProbe", "readinessProbe"):
        probe = container[probe_name]
        command = probe["exec"]["command"]
        assert command[0] == "python3" and command[1] == "-c"
        script = command[2]
        assert "/v1/systemone" in script
        assert "POST" in script
        assert "sys.exit(0 if resp.status == 200" in script
        assert probe["timeoutSeconds"] >= 10
    # The two probes share the same exec check (startupProbe carries the shared
    # YAML anchor); only the failure budget differs, since startup legitimately
    # tolerates the multi-minute cold weight load this same request also triggers.
    assert container["startupProbe"]["exec"] == container["readinessProbe"]["exec"]
    assert container["startupProbe"]["periodSeconds"] == container["readinessProbe"]["periodSeconds"]
    assert container["startupProbe"]["failureThreshold"] > container["readinessProbe"]["failureThreshold"]
    assert container["startupProbe"]["failureThreshold"] * container["startupProbe"]["periodSeconds"] >= 600
    assert service["metadata"]["name"] == "von"
    assert service["metadata"]["namespace"] == namespace["metadata"]["name"]
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["selector"] == deployment["spec"]["selector"]["matchLabels"]
    assert service["spec"]["ports"] == [{"port": 8000, "targetPort": 8000}]


def test_von_disables_privilege_escalation():
    deployment = k8s_manifest("von-deployment.yaml")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["securityContext"]["allowPrivilegeEscalation"] is False


def test_reconciler_image_and_workload_are_scoped_and_hardened():
    image = (MODULE / "reconciler/Dockerfile").read_text()
    assert "COPY modules/gateway/src /app/src" in image
    assert "COPY modules/smart-gateway/endpoint/reconciler /app/reconciler" in image
    assert 'CMD ["python", "-m", "reconciler.worker"]' in image
    assert "USER 65532:65532" in image
    resources = list(yaml.safe_load_all((MODULE / "k8s/reconciler.yaml").read_text()))
    service_account, role, binding, deployment = resources
    assert service_account["metadata"]["namespace"] == "adp-gateway"
    assert service_account["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == "REPLACE_WITH_RECONCILER_ROLE_ARN"
    assert role["metadata"]["namespace"] == "smart-gateway"
    assert role["rules"] == [
        {"apiGroups": ["apps"], "resources": ["deployments/scale"], "resourceNames": ["von"], "verbs": ["get", "patch"]},
        {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": ["von"], "verbs": ["get", "patch"]},
    ]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "smart-endpoint-reconciler", "namespace": "adp-gateway"}]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    pod = deployment["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == service_account["metadata"]["name"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    container = pod["containers"][0]
    assert container["image"] == "REPLACE_WITH_SMART_ENDPOINT_RECONCILER_IMAGE"
    security = container["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"]["drop"] == ["ALL"]
    assert container["envFrom"] == [{"configMapRef": {"name": "bedrockgateway-config"}}]
    # #9704: the explicit command lets sync-gateway-writers.py recognise and exclude this process.
    assert container["command"] == ["python", "-m", "reconciler.worker"]


def test_reconciler_database_role_only_trusts_its_own_service_account():
    infrastructure = (MODULE / "infra/build.tf").read_text()
    assert 'values   = ["system:serviceaccount:adp-gateway:smart-endpoint-reconciler"]' in infrastructure
    assert 'actions = ["sts:AssumeRoleWithWebIdentity"]' in infrastructure
    assert 'Action   = ["rds-db:connect"]' in infrastructure
    assert 'dbuser:*/${var.rds_username}' in infrastructure


def test_push_only_deploy_publishes_both_images_and_applies_manifests():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    deploy = workflow["jobs"]["deploy"]
    assert deploy["name"] == "Smart Endpoint Deploy"
    assert deploy["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert deploy["needs"] == ["static", "test"]
    assert deploy["runs-on"] == "arc-runner-deploy"
    assert deploy["environment"] == "adp-smart-endpoint-deploy-dev"
    steps = deploy["steps"]
    assert next(step for step in steps if step.get("uses") == "./.github/actions/trusted-deployment")["with"]["role_arn"] == "${{ vars.ADP_DEPLOY_ROLE_ARN }}"
    apply = next(step["run"] for step in steps if step.get("name") == "Apply bounded GPU pool and image repositories")
    assert "terraform plan" in apply and "terraform apply" in apply
    assert '"delete" in change["change"]["actions"]' in apply
    build = next(step for step in steps if step.get("uses") == "./.github/actions/codebuild-run")
    assert build["with"]["project_name"] == "adp-dev-smart-endpoint-image-build"
    buildspec = yaml.safe_load((MODULE.parents[2] / "codebuild/bs-smart-endpoint-build.yml").read_text())
    commands = "\n".join(buildspec["phases"]["build"]["commands"])
    assert "docker push \"$REGISTRY/smart-gateway-von:$IMAGE_TAG\"" in commands
    assert "docker push \"$REGISTRY/smart-endpoint-reconciler:$IMAGE_TAG\"" in commands
    publish = next(step["run"] for step in steps if step.get("name") == "Apply namespaced workloads with published image digests")
    assert "kubectl apply -f modules/smart-gateway/endpoint/k8s/namespace.yaml" in publish
    assert "kubectl apply -f -" in publish
    assert "REPLACE_WITH_SMART_ENDPOINT_RECONCILER_IMAGE" in publish
    assert "REPLACE_WITH_SMART_GATEWAY_VON_IMAGE" in publish
    assert "REPLACE_WITH_RECONCILER_ROLE_ARN" in publish
    assert "terraform output -raw reconciler_role_arn" in apply
    assert publish.count("sha256:[0-9a-f]{64}") == 2
    assert "for manifest in von-networkpolicy.yaml von-service.yaml reconciler.yaml" in publish
    assert "von-deployment.yaml | python modules/smart-gateway/endpoint/deploy_von.py" in publish
    assert "for manifest in von-deployment.yaml" not in publish


def test_von_network_policy_admits_only_the_classifier_port():
    """#9709: von is scoped by this policy; the NodeClass itself stays DefaultAllow so probes and the gateway reach it."""
    policy = k8s_manifest("von-networkpolicy.yaml")
    assert policy["kind"] == "NetworkPolicy" and policy["metadata"]["namespace"] == "smart-gateway"
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "von"}}
    assert policy["spec"]["policyTypes"] == ["Ingress"] and "egress" not in policy["spec"]
    assert policy["spec"]["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8000}]}]
    workflow = (MODULE.parents[2] / ".github/workflows/smart-endpoint.yml").read_text()
    assert "for manifest in von-networkpolicy.yaml von-service.yaml reconciler.yaml" in workflow


def test_gpu_node_class_is_default_allow():
    """#9709: DefaultDeny blocked kubelet probes and the gateway; the NetworkPolicy scopes von instead."""
    assert terraform_manifest("von_node_class")["spec"]["networkPolicy"] == "DefaultAllow"
