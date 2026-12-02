"""Protected references cannot become source-controlled or fabricated qualification."""

import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("l5_transform_config", ROOT / "modules/gateway/scripts/l5-transform-config.py")
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)
BUCKET = "example-private-transform-artifacts"


def inputs():
    return {
        "ADP_" + CONFIG.BUCKET: BUCKET,
        **{
            "ADP_" + name: json.dumps({"bucket": BUCKET, "key": key, "version": "A.b+c/d==", "sha256": "a" * 64})
            for name, key in CONFIG.REFERENCES.items()
        },
    }


@pytest.mark.parametrize("invalid", ["*", "s3://bucket", "bad bucket", "127.0.0.1", "bucket..name", "bucket\nother"])
def test_bucket_selection_rejects_unsafe_or_non_bucket_values(invalid):
    with pytest.raises(ValueError):
        CONFIG.selected({"ADP_" + CONFIG.BUCKET: invalid})


@pytest.mark.parametrize("name", CONFIG.REFERENCES)
@pytest.mark.parametrize(
    "field,value",
    [
        ("bucket", "another-private-bucket"),
        ("key", "source/chosen.json"),
        ("version", "null"),
        ("version", ""),
        ("version", "$(touch /tmp/unsafe)"),
        ("version", "bad'|&value"),
        ("version", None),
        ("sha256", "A" * 64),
        ("unknown", True),
    ],
)
def test_immutable_references_require_exact_bucket_key_version_and_digest(name, field, value):
    env = inputs()
    ref = json.loads(env["ADP_" + name])
    ref[field] = value
    env["ADP_" + name] = json.dumps(ref)
    with pytest.raises(ValueError):
        CONFIG.selected(env)


def installation(expected):
    container = {
        "name": "bedrockgateway",
        "image": "example/image@sha256:abc",
        "env": [{"name": name, "value": value} for name, value in expected.items()],
    }
    deployment = {
        "metadata": {"name": "bedrockgateway", "generation": 3},
        "status": {"observedGeneration": 3},
        "spec": {"template": {"spec": {"containers": [deepcopy(container)]}}},
    }
    pods = {
        "items": [{"metadata": {}, "spec": {"containers": [deepcopy(container)]}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]
    }
    return deployment, pods


def test_empty_and_configured_declarations_never_claim_native_qualification():
    for raw in ({}, inputs()):
        expected = CONFIG.selected(raw)
        deployment, pods = installation(expected)
        if not raw:
            for container in (deployment["spec"]["template"]["spec"]["containers"][0], pods["items"][0]["spec"]["containers"][0]):
                for entry in container["env"]:
                    del entry["value"]
        report = CONFIG.verify(deployment, pods, expected)
        assert report["native_qualification"] == "not_established"
        assert all(report["configured"].values()) is bool(raw)
    for name in CONFIG.REFERENCES:
        env = inputs()
        del env["ADP_" + CONFIG.BUCKET]
        with pytest.raises(ValueError):
            CONFIG.selected(env)


@pytest.mark.parametrize("mismatch", ["value", "missing", "duplicate", "valueFrom", "image", "unready", "generation", "no_pods"])
def test_runtime_drift_refuses_a_successful_installation_receipt(mismatch):
    expected = CONFIG.selected(inputs())
    deployment, pods = installation(expected)
    actual = pods["items"][0]["spec"]["containers"][0]
    if mismatch == "value":
        actual["env"][1]["value"] = ""
    elif mismatch == "missing":
        actual["env"] = []
    elif mismatch == "duplicate":
        actual["env"] *= 2
    elif mismatch == "valueFrom":
        actual["env"][0]["valueFrom"] = {"secretKeyRef": {"name": "foreign", "key": "bucket"}}
    elif mismatch == "image":
        actual["image"] = "example/image@sha256:old"
    elif mismatch == "unready":
        pods["items"][0]["status"]["conditions"][0]["status"] = "False"
    elif mismatch == "generation":
        deployment["status"]["observedGeneration"] = 2
    else:
        pods["items"] = []
    with pytest.raises(ValueError):
        CONFIG.verify(deployment, pods, expected)


def test_both_deployments_use_protected_inputs_and_verify_serving_pods():
    workflow = yaml.load((ROOT / ".github/workflows/gateway-deploy.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["deploy-backend"]
    assert job["environment"] == "adp-gateway-deploy-${{ inputs.environment || 'dev' }}"
    template = yaml.safe_load((ROOT / "modules/gateway/k8s/deployment.yaml").read_text())
    for name in (CONFIG.BUCKET, *CONFIG.REFERENCES):
        assert job["env"]["ADP_" + name] == "${{ vars.ADP_" + name + " }}"
        CONFIG.container(template["spec"]["template"]["spec"], {name: "__" + name + "__"})
        for path in (".github/workflows/gateway-deploy.yml", "platform/scripts/deploy-all.sh"):
            source = (ROOT / path).read_text()
            assert f'l5-transform-config.py" validate --field {name}' in source
            assert f"s|__{name}__|${{{name}}}|g" in source
            assert 'l5-transform-config.py" verify --namespace' in source
    assert any("prepare-gateway-control.sh" in step.get("run", "") for step in job["steps"])
    staging = (ROOT / "modules/gateway/scripts/prepare-gateway-control.sh").read_text()
    assert "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/l5-transform-config.py" in staging
