"""Gateway archive selection is explicit and verified on the serving pod declaration."""

import importlib.util
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("l5_archive_config", ROOT / "modules/gateway/scripts/l5-archive-config.py")
ARCHIVE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ARCHIVE)
BUCKET = "example-installed-private-archive"


def installation(value=BUCKET):
    container = {"name": "bedrockgateway", "image": "example/image@sha256:abc", "env": [{"name": "L5_ARCHIVE_BUCKET", "value": value}]}
    deployment = {
        "metadata": {"name": "bedrockgateway", "generation": 3},
        "status": {"observedGeneration": 3},
        "spec": {"template": {"spec": {"containers": [deepcopy(container)]}}},
    }
    pods = {
        "items": [
            {
                "metadata": {"name": "current-pod"},
                "spec": {"containers": [deepcopy(container)]},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
        ]
    }
    return deployment, pods


@pytest.mark.parametrize("invalid", ["*", "s3://example-archive", "bad archive", "bucket\nother", "__L5_ARCHIVE_BUCKET__"])
def test_only_explicit_bucket_names_can_reach_rendering(invalid):
    with pytest.raises(ValueError, match="one existing private"):
        ARCHIVE.selected_bucket(invalid)


def test_empty_selection_stays_unqualified_and_configured_readback_is_exact():
    assert ARCHIVE.selected_bucket("") == ""
    empty = ARCHIVE.verify(*installation(""), "")
    assert not empty["archive_configured"] and empty["native_qualification"] == "not_established"
    observed = ARCHIVE.verify(*installation(), BUCKET)
    assert observed["archive_configured"] and observed["ready_pods"] == 1
    assert observed["native_qualification"] == "not_established"


def test_kubernetes_omits_empty_env_values_without_omitting_the_declaration():
    deployment, pods = installation("")
    del deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"]
    del pods["items"][0]["spec"]["containers"][0]["env"][0]["value"]
    assert ARCHIVE.verify(deployment, pods, "")["archive_configured"] is False
    pods["items"][0]["spec"]["containers"][0]["env"][0]["valueFrom"] = {"secretKeyRef": {"name": "unknown", "key": "bucket"}}
    with pytest.raises(ValueError):
        ARCHIVE.verify(deployment, pods, "")


@pytest.mark.parametrize("mismatch", ["deployment", "pod", "missing", "duplicate", "unready", "old_image", "generation", "no_pods"])
def test_missing_or_stale_runtime_selection_refuses_readback(mismatch):
    deployment, pods = installation()
    actual = pods["items"][0]["spec"]["containers"][0]
    if mismatch == "deployment":
        deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "another-bucket"
    elif mismatch == "pod":
        actual["env"][0]["value"] = "another-bucket"
    elif mismatch == "missing":
        actual["env"] = []
    elif mismatch == "duplicate":
        actual["env"] *= 2
    elif mismatch == "unready":
        pods["items"][0]["status"]["conditions"][0]["status"] = "False"
    elif mismatch == "old_image":
        actual["image"] = "example/image@sha256:old"
    elif mismatch == "generation":
        deployment["status"]["observedGeneration"] = 2
    else:
        pods["items"] = []
    with pytest.raises(ValueError):
        ARCHIVE.verify(deployment, pods, BUCKET)


def test_current_workflow_and_full_deploy_render_and_verify_the_same_optional_selection():
    workflow = yaml.load((ROOT / ".github/workflows/gateway-deploy.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["deploy-backend"]
    assert job["environment"] == "adp-gateway-deploy-${{ inputs.environment || 'dev' }}"
    assert job["env"]["ADP_L5_ARCHIVE_BUCKET"] == "${{ vars.ADP_L5_ARCHIVE_BUCKET }}"
    assert any('l5-archive-config.py" verify --namespace' in step.get("run", "") for step in job["steps"])
    template = yaml.safe_load((ROOT / "modules/gateway/k8s/deployment.yaml").read_text())
    ARCHIVE.container(template["spec"]["template"]["spec"], "__L5_ARCHIVE_BUCKET__")
    for path in (".github/workflows/gateway-deploy.yml", "platform/scripts/deploy-all.sh"):
        content = (ROOT / path).read_text()
        assert 'l5-archive-config.py" validate' in content
        assert "s|__L5_ARCHIVE_BUCKET__|${L5_ARCHIVE_BUCKET}|g" in content
        assert 'l5-archive-config.py" verify --namespace' in content
