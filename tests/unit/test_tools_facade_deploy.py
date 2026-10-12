"""Release receipts are tied to the selected source and observed ECR image."""

import importlib.util
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/tools-facade-deploy.yml"
SPEC = importlib.util.spec_from_file_location("facade_receipt", ROOT / "modules/tools/scripts/facade_receipt.py")
RECEIPT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECEIPT)


def environment():
    digest = "sha256:" + "a" * 64
    return {
        "ADP_SOURCE_REVISION": "b" * 40,
        "ADP_WORKFLOW_REVISION": "c" * 40,
        "ADP_ACCOUNT_ID": "123456789012",
        "AWS_REGION": "us-east-1",
        "ADP_ENVIRONMENT": "dev",
        "ADP_TOOLS_EKS_CLUSTER_NAME": "adp-dev-eks-cluster",
        "ADP_TOOLS_NAMESPACE": "adp-tools",
        "DEPLOYED_IMAGE": f"123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-tools-facade@{digest}",
        "OBSERVED_ECR_DIGEST": digest,
        "GITHUB_REPOSITORY_ID": "10",
        "GITHUB_RUN_ID": "20",
        "GITHUB_RUN_ATTEMPT": "1",
    }


def test_verified_digest_produces_engine_release_and_context(tmp_path, monkeypatch):
    values = environment()
    context, release = RECEIPT.evidence(values)
    assert release["image_digest"] == values["OBSERVED_ECR_DIGEST"]
    assert release["source_revision"] == context["source_revision"]
    assert release["resource_id"] == context["resource_id"]
    assert "image" not in release
    assert release["assets"] == {}
    assert release["produced_at"].endswith("+00:00")
    monkeypatch.setattr(RECEIPT.os, "environ", values | {"RUNNER_TEMP": str(tmp_path)})
    RECEIPT.main()
    assert (tmp_path / "adp-release-tools-facade/release.json").is_file()
    assert (tmp_path / "adp-deployment-context/deployment-context.json").is_file()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("OBSERVED_ECR_DIGEST", "sha256:" + "0" * 64),
        ("DEPLOYED_IMAGE", "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-tools-facade:latest"),
        ("DEPLOYED_IMAGE", "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "a" * 64),
        ("ADP_SOURCE_REVISION", "main"),
        ("GITHUB_RUN_ATTEMPT", "0"),
    ],
)
def test_unverifiable_release_is_rejected(key, value):
    with pytest.raises(ValueError):
        RECEIPT.evidence(environment() | {key: value})


def test_workflow_routes_push_to_dev_and_dispatch_to_protected_environment():
    source = WORKFLOW.read_text()
    assert "branches: [main]" in source
    assert "- 'modules/tools/facade/**'" in source
    assert "environment: adp-tools-deploy-${{ inputs.environment || 'dev' }}" in source
    assert "git merge-base --is-ancestor" in source
    assert "git show \"$ADP_WORKFLOW_REVISION:.github/workflows/tools-facade-deploy.yml\"" in source
    assert "bash modules/tools/deploy.sh --facade" in source
    assert "aws ecr describe-images --repository-name adp-tools-facade" in source
    assert "name: adp-release-tools-facade-${{ github.run_attempt }}" in source
    assert "if-no-files-found: error" in source
    assert "adp-deployment-context-tools-facade-deploy.yml-${{ github.run_attempt }}" in source
    assert "imageDetails[0].imageTags" in source
    assert "kubectl rollout status deployment/tools-facade" in source
    assert "docker build" not in source
    assert "docker push" not in source
    assert "kubectl set image" not in source
    assert "terraform apply" not in source


@pytest.mark.parametrize(
    ("digest", "event", "accepted"),
    [
        ("", "push", True),
        ("sha256:" + "a" * 64, "workflow_dispatch", True),
        ("sha256:broken", "workflow_dispatch", False),
        ("sha256:" + "a" * 64, "push", False),
        ("sha256:" + "a" * 64 + "$(exit 0)", "workflow_dispatch", False),
    ],
)
def test_rollback_request_is_validated_before_protected_job(digest, event, accepted):
    source = WORKFLOW.read_text()
    section = source.split("      - name: Validate rollback request before protected deployment\n", 1)[1]
    shell = textwrap.dedent(section.split("        run: |\n", 1)[1].split("      - uses: actions/checkout@v4", 1)[0])
    result = subprocess.run(
        ["bash", "-c", shell],
        env=os.environ | {"ROLLBACK_DIGEST": digest, "GITHUB_EVENT_NAME": event},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted


def test_rollback_routes_to_shared_stage_and_skips_build_tests():
    source = WORKFLOW.read_text()
    assert "rollback_to_digest:" in source
    assert source.count("if: inputs.rollback_to_digest == ''") == 4
    assert "ADP_TOOLS_FACADE_ROLLBACK_IMAGE=" in source
    assert '[[ "$current_image" != "$ADP_TOOLS_FACADE_ROLLBACK_IMAGE" ]]' in source
    assert "bash modules/tools/deploy.sh --facade" in source
    assert 'kubectl rollout status deployment/tools-facade -n "$ADP_TOOLS_NAMESPACE" --timeout=110s' in source
    assert '[[ "$deployed_image" == "$ADP_TOOLS_FACADE_ROLLBACK_IMAGE" ]]' in source
    assert "kubectl set image" not in source


def test_rollback_receipt_names_previous_digest_without_mislabeling_source():
    values = environment()
    values["ADP_TOOLS_FACADE_ROLLBACK_DIGEST"] = values["OBSERVED_ECR_DIGEST"]
    context, release = RECEIPT.evidence(values)
    assert context["inputs"]["rollback_to_digest"] == release["image_digest"]
    with pytest.raises(ValueError, match="requested digest"):
        RECEIPT.evidence(values | {"ADP_TOOLS_FACADE_ROLLBACK_DIGEST": "sha256:" + "0" * 64})
