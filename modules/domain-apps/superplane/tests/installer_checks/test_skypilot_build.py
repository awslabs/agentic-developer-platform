"""Execute the selected builder with isolated registry and container transports."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[5]
MODULE = ROOT / "modules/domain-apps/superplane"


@pytest.mark.parametrize(
    "failure", [None, "verification", "context", "repository", "base"]
)
@pytest.mark.parametrize("existing", [False, True])
def test_selected_skypilot_build_verifies_before_publication(
    tmp_path, failure, existing
):
    context = tmp_path / "modules/domain-apps/superplane/images/skypilot"
    context.mkdir(parents=True)
    shutil.copyfile(MODULE / "images/skypilot/Dockerfile", context / "Dockerfile")
    log = tmp_path / "effects.jsonl"
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    program = (
        f"#!{sys.executable}\n"
        + """import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
with open(os.environ["EFFECTS"], "a") as output:
    output.write(json.dumps([name, *sys.argv[1:]]) + "\\n")
if name == "aws" and sys.argv[1:3] == ["ecr", "get-login-password"]:
    print("fixture-only-password")
if name == "docker" and sys.argv[1] == "login":
    sys.stdin.read()
if name == "verify_container.py" and os.environ["VERIFY_FAILURE"] == "true":
    sys.exit(2)
"""
    )
    for path in (tools / "aws", tools / "docker", context / "verify_container.py"):
        path.write_text(program)
        path.chmod(0o755)
    source = "a" * 40
    environment = {
        "PATH": str(tools) + os.pathsep + os.defpath,
        "EFFECTS": str(log),
        "VERIFY_FAILURE": str(failure == "verification").lower(),
        "ORIGIN_REVISION": source,
        "SOURCE_PATH": "images/skypilot",
        "ECR_REPO": "adp-superplane-skypilot",
        "ACCOUNT_ID": "111111111111",
        "AWS_REGION": "us-east-1",
        "IMAGE_TAG": source,
        "REGISTRY": "111111111111.dkr.ecr.us-east-1.amazonaws.com",
    }
    if failure == "context":
        environment["SOURCE_PATH"] = "executor"
    if failure == "repository":
        environment["ECR_REPO"] = "other-repository"
    if existing or failure == "base":
        environment["SKYPILOT_EXISTING_BASE"] = (
            environment["REGISTRY"] + "/adp-superplane-skypilot@sha256:" + "b" * 64
        )
    if failure == "base":
        environment["SKYPILOT_EXISTING_BASE"] = environment[
            "SKYPILOT_EXISTING_BASE"
        ].replace("111111111111", "222222222222")
    result = subprocess.run(
        ["bash", str(MODULE / "releases/build-image.sh"), "skypilot-api"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
    )
    calls = (
        [json.loads(line) for line in log.read_text().splitlines()]
        if log.exists()
        else []
    )
    assert (result.returncode == 0) is (failure is None), result.stderr
    if failure in {"context", "repository", "base"}:
        assert calls == []
        return
    build = next(call for call in calls if call[:2] == ["docker", "build"])
    assert build[-1] == "modules/domain-apps/superplane/images/skypilot"
    assert f"org.opencontainers.image.revision={source}" in build
    contract = (
        "skypilot-0.12.3-nebius-existing-v1"
        if existing
        else "skypilot-0.14.3-retained-v1"
    )
    assert "com.adp.superplane.skypilot-contract=" + contract in build
    if existing:
        assert (
            "modules/domain-apps/superplane/images/skypilot/Dockerfile.nebius-existing"
            in build
        )
        assert (
            "org.opencontainers.image.base.name="
            + environment["SKYPILOT_EXISTING_BASE"]
            in build
        )
        verification = next(call for call in calls if call[0] == "verify_container.py")
        assert verification[-2:] == ["--expected-version", "0.12.3"]
    verified = next(
        index for index, call in enumerate(calls) if call[0] == "verify_container.py"
    )
    pushes = [
        index for index, call in enumerate(calls) if call[:2] == ["docker", "push"]
    ]
    assert pushes == [] if failure else pushes[0] > verified


def test_coordinator_calls_the_existing_scoped_build_workflow():
    jobs = yaml.safe_load(
        (ROOT / ".github/workflows/superplane-k8s-deploy.yml").read_text()
    )["jobs"]
    selected = jobs["build-skypilot"]
    assert selected["uses"] == "./.github/workflows/superplane-api-build.yml"
    assert selected["with"] == {"coordinated": True, "component": "skypilot-api"}
    assert "build-skypilot" in jobs["release-artifact"]["needs"]
    assert (
        '"skypilot":"${{ needs.build-skypilot.result }}"'
        in jobs["release-artifact"]["env"]["RELEASE_OUTCOMES"]
    )
    builder = yaml.safe_load(
        (ROOT / ".github/workflows/superplane-api-build.yml").read_text()
    )["jobs"]["build-skypilot"]
    assert "refs/heads/main" in builder["if"]
    config = next(
        step
        for step in builder["steps"]
        if step.get("uses") == "./.github/actions/aws-workflow-config"
    )
    assert config["with"]["profile"] == "superplane-build"
    settings = next(
        step
        for step in builder["steps"]
        if step.get("name") == "Resolve AWS deployment settings"
    )
    assert (
        settings["env"]["CONFIG_BUILD_PROJECT"]
        == "${{ env.ADP_SUPERPLANE_SKYPILOT_PROJECT }}"
    )
    assert builder["steps"].index(config) < builder["steps"].index(settings)
    dispatch = next(
        step
        for step in builder["steps"]
        if step.get("uses") == "./.github/actions/codebuild-run"
    )
    assert dispatch["with"]["source_revision"] == "${{ github.sha }}"
    assert (
        dispatch["with"]["buildspec"]
        == "modules/domain-apps/superplane/releases/buildspecs/api.yml"
    )
