import hashlib
import json
from pathlib import Path

import pytest
import yaml

from modules.tools.agentcore.infra.shared_receipt import receipt
from modules.tools.scripts.release_scope import verify_shared_receipt


ROOT = Path(__file__).resolve().parents[4]
ACCOUNT = "123456789012"
REGION = "us-east-1"
SOURCE = "a" * 40
FUNCTION = "example-shared"
DEPLOYMENT = "example-browser"
NAMESPACE = "example-browser-ns"


def inputs(tmp_path):
    backend = tmp_path / "backend.hcl"
    variables = tmp_path / "private.tfvars"
    backend.write_text('bucket = "fictional-state"\nkey = "approved/tools/agentcore/current.tfstate"\n')
    variables.write_text('aws_account_id = "123456789012"\n')
    repository = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/"
    return {"BACKEND": str(backend), "TFVARS": str(variables), "STATE_BUCKET": "fictional-state",
            "STATE_KEY": "approved/tools/agentcore/current.tfstate", "SOURCE_SHA": SOURCE,
            "EXPECTED_AWS_ACCOUNT_ID": ACCOUNT, "AWS_REGION": REGION, "TARGET_ENVIRONMENT": "dev",
            "WORKFLOW_REVISION": "d" * 40, "RELEASE_MODE": "apply",
            "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2",
            "LAMBDA_REPO": repository + "example_lambda", "BROWSER_REPO": repository + "example-browser",
            "TF_VAR_image_uri": repository + "example_lambda@sha256:" + "b" * 64,
            "TF_VAR_browser_service_image": repository + "example-browser@sha256:" + "c" * 64}


def observer(environment, *, changed=None):
    outputs = {name: {"value": value} for name, value in
               (("lambda_name", FUNCTION), ("browser_deployment_name", DEPLOYMENT),
                ("browser_deployment_namespace", NAMESPACE))}
    results = {
        "aws sts get-caller-identity": ACCOUNT + "\n",
        "terraform output": outputs,
        "aws lambda get-function": {"Configuration": {"FunctionName": FUNCTION, "State": "Active",
                                         "LastUpdateStatus": "Successful"},
                       "Code": {"ResolvedImageUri": environment["TF_VAR_image_uri"]}},
        "kubectl get deployment": {"metadata": {"name": DEPLOYMENT, "generation": 3},
                                   "spec": {"replicas": 1, "template": {"spec": {"containers": [
                                       {"name": "browser", "image": environment["TF_VAR_browser_service_image"]}]}}},
                                   "status": {"observedGeneration": 3, "readyReplicas": 1, "updatedReplicas": 1}},
        "kubectl get pods": {"items": [{"metadata": {"name": "example-browser-pod"},
                                         "status": {"phase": "Running", "containerStatuses": [{
                                             "name": "browser", "ready": True,
                                             "image": environment["TF_VAR_browser_service_image"],
                                             "imageID": "docker-pullable://" + environment["TF_VAR_browser_service_image"]}]}}]},
        "kubectl rollout status": "ready\n",
        "terraform state": b'{"serial": 7}',
    }
    results.update(changed or {})
    calls = []

    def read(*arguments):
        calls.append(arguments)
        key = " ".join(word for word in arguments[:3] if not word.startswith("-chdir="))
        if arguments[0] == "terraform":
            key = "terraform " + arguments[2]
        if arguments[:3] == ("kubectl", "get", "deployment"):
            key = "kubectl get deployment"
        if arguments[:3] == ("kubectl", "get", "pods"):
            key = "kubectl get pods"
        result = results[key]
        return result if isinstance(result, bytes) else (result if isinstance(result, str) else json.dumps(result)).encode()

    return read, calls


def test_apply_receipt_binds_source_config_state_and_two_independent_runtime_reads(tmp_path):
    environment = inputs(tmp_path)
    read, calls = observer(environment)
    evidence = receipt(environment, read)
    assert evidence["mode"] == "apply" and evidence["evidence_type"] == "independent-runtime"
    assert (evidence["source_revision"], evidence["run_id"], evidence["run_attempt"]) == (SOURCE, 42, 2)
    assert evidence["workflow_revision"] == "d" * 40
    assert evidence["config"]["tfvars_sha256"] == hashlib.sha256(Path(environment["TFVARS"]).read_bytes()).hexdigest()
    assert evidence["state_sha256"] == hashlib.sha256(b'{"serial": 7}').hexdigest()
    assert evidence["images"]["lambda"]["runtime"] == environment["TF_VAR_image_uri"]
    assert evidence["images"]["browser"]["runtime"] == environment["TF_VAR_browser_service_image"]
    assert any(call[:3] == ("aws", "lambda", "get-function") for call in calls)
    assert any(call[:3] == ("kubectl", "get", "pods") for call in calls)
    assert environment["STATE_KEY"] not in json.dumps(evidence)
    assert Path(environment["TFVARS"]).read_text() not in json.dumps(evidence)
    receipt_path = tmp_path / "shared-receipt.json"
    receipt_path.write_text(json.dumps(evidence))
    assert verify_shared_receipt(receipt_path, source=SOURCE, environment="dev", account=ACCOUNT) == evidence



@pytest.mark.parametrize("change,expected", [
    ({"aws lambda get-function": {"Configuration": {"FunctionName": FUNCTION, "State": "Active",
                                         "LastUpdateStatus": "Successful"}, "Code": {"ResolvedImageUri": "old-image"}}}, "Lambda"),
    ({"kubectl get pods": {"items": []}}, "Browser"),
    ({"kubectl get pods": {"items": [{"status": {"phase": "Running", "containerStatuses": []}}]}}, "Browser"),
    ({"terraform state": b""}, "state"),
])
def test_missing_or_mixed_runtime_cannot_claim_success(tmp_path, change, expected):
    environment = inputs(tmp_path)
    read, _ = observer(environment, changed=change)
    with pytest.raises(ValueError, match=expected):
        receipt(environment, read)

@pytest.mark.parametrize("release_mode", ["plan", ""])
def test_plan_mode_rejects_receipt_before_any_provider_read(tmp_path, release_mode):
    environment = inputs(tmp_path)
    environment["RELEASE_MODE"] = release_mode
    with pytest.raises(ValueError, match="protected shared apply"):
        receipt(environment, lambda *arguments: pytest.fail("plan contacted runtime provider"))


def test_plan_only_workflow_cannot_write_applied_receipt():
    workflow = yaml.load((ROOT / ".github/workflows/shared-agentcore-tools-deploy.yml").read_text(),
                         Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["tools"]["steps"]
    apply = next(index for index, step in enumerate(steps) if step.get("name") == "Explicitly apply the reviewed saved plan")
    receipt_step = steps[apply + 1]
    assert receipt_step["if"] == "inputs.mode == 'apply'"
    assert "shared_receipt.py" in receipt_step["run"]
    assert "--if-none-match '*'" in receipt_step["run"]
    assert "codebuild/artifacts/shared-agentcore-tools/" in receipt_step["run"]
    ci = (ROOT / ".github/workflows/tools-ci.yml").read_text()
    assert "python -m pytest -q modules/tools/agentcore/tests/test_shared_receipt.py" in ci


def test_browser_pod_different_runtime_digest_blocks_receipt(tmp_path):
    environment = inputs(tmp_path)
    read, _ = observer(environment)

    def changed_image(*arguments):
        observation = read(*arguments)
        if arguments[:3] == ("kubectl", "get", "pods"):
            pods = json.loads(observation)
            pods["items"][0]["status"]["containerStatuses"][0]["imageID"] = "containerd://sha256:" + "d" * 64
            return json.dumps(pods).encode()
        return observation


    with pytest.raises(ValueError, match="Browser pod runtime image"):
        receipt(environment, changed_image)
