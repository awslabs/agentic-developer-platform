"""Keep the tools PR lane independent of gateway CI."""

import os
import json
import shlex
import subprocess
import textwrap
import importlib.util
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


def _pull_request_paths(workflow: str) -> list[str]:
    source = yaml.load((WORKFLOWS / workflow).read_text(), Loader=yaml.BaseLoader)
    paths = source["on"]["pull_request"]["paths"]
    assert isinstance(paths, list), f"{workflow} must filter pull requests"
    return paths


def _selected(paths: list[str], changed_file: str) -> bool:
    selected = False
    for path in paths:
        if fnmatchcase(changed_file, path.removeprefix("!")):
            selected = not path.startswith("!")
    return selected


@pytest.mark.parametrize(
    "changed_file",
    [
        "modules/tools/facade/pyproject.toml",
        "modules/tools/facade/tools_facade/server.py",
        "modules/tools/facade/tests/test_workload.py",
        "modules/tools/facade/Dockerfile",
        "modules/tools/facade/k8s/deployment.yaml",
    ],
)
def test_facade_only_change_selects_tools_but_not_gateway_ci(changed_file):
    gateway_paths = _pull_request_paths("gateway-ci.yml")
    assert "!modules/tools/facade/**" in gateway_paths
    assert _selected(_pull_request_paths("tools-ci.yml"), changed_file)
    assert not _selected(gateway_paths, changed_file)


def test_tools_ci_runs_real_checks_without_publishing():
    source = (WORKFLOWS / "tools-ci.yml").read_text()
    assert "runs-on: arc-runner-org" in source
    for package in ("facade", "interceptor"):
        assert f"ruff check modules/tools/{package}" in source
        assert f"pytest -q modules/tools/{package}/tests" in source
        assert f"if: steps.packages.outputs.{package} == 'true'" in source
    assert "if: needs.verify.outputs.facade == 'true'" in source
    assert "python -m pytest -q tests/unit/test_tools_ci.py" in source
    assert "docker build" not in source
    assert "docker push" not in source
    assert "needs: verify" in source
    assert "uses: ./.github/actions/codebuild-run" in source
    assert (
        "service_role_arn: arn:aws:iam::${{ steps.identity.outputs.id }}:role/adp-dev-codebuild-gateway-pr"
        in source
    )
    assert "source_namespace: adp-dev-gateway-build-pr" in source
    assert "buildspec: codebuild/bs-tools-facade-smoke.yml" in source
    assert "configure-aws-credentials" not in source
    assert 'python .github/scripts/tools_ci_packages.py --base "$BASE_SHA"' in source
    assert "fetch-depth: 0" in source
    assert "-e 'modules/gateway[dev]' -e modules/tools -e modules/tools/facade" in source
    assert "-e modules/tools -e 'modules/tools/facade[dev]'" in source


def test_tools_ci_installs_check_tools_with_gateway_dev_extra():
    workflow = yaml.load(
        (WORKFLOWS / "tools-ci.yml").read_text(), Loader=yaml.BaseLoader
    )
    steps = workflow["jobs"]["verify"]["steps"]
    dependencies = next(
        step["run"]
        for step in steps
        if step.get("name") == "Install workflow test dependencies"
    )
    assert {"pytest==9.0.3", "pytest-asyncio==1.4.0", "PyYAML==6.0.3", "ruff==0.9.6"} <= set(
        shlex.split(dependencies)
    )
    interceptor = next(
        step["run"]
        for step in steps
        if step.get("name") == "Verify interceptor package"
    )
    assert shlex.split(interceptor.splitlines()[0]) == [
        "python",
        "-m",
        "pip",
        "install",
        "-e",
        "modules/tools/interceptor",
    ]


def _selector():
    path = WORKFLOWS.parents[1] / ".github/scripts/tools_ci_packages.py"
    spec = importlib.util.spec_from_file_location("tools_ci_packages", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.packages


def test_pipeline_can_bootstrap_before_application_stories(tmp_path):
    assert _selector()(tmp_path, None) == {"facade": False, "interceptor": False}


def test_present_package_cannot_skip_missing_prerequisites(tmp_path):
    (tmp_path / "modules/tools/facade").mkdir(parents=True)
    with pytest.raises(ValueError, match="Incomplete Tools package"):
        _selector()(tmp_path, None)


def test_packages_enable_independently(tmp_path):
    path = tmp_path / "modules/tools/interceptor"
    (path / "tests").mkdir(parents=True)
    (path / "pyproject.toml").write_text("[project]\n")
    assert _selector()(tmp_path, None) == {"facade": False, "interceptor": True}


def test_removing_existing_package_cannot_turn_checks_green(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "modules/tools/interceptor"
    path.mkdir(parents=True)
    (path / "pyproject.toml").write_text("[project]\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True
    ).strip()
    (path / "pyproject.toml").unlink()
    path.rmdir()
    with pytest.raises(ValueError, match="removed"):
        _selector()(tmp_path, base)


def test_unresolved_base_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="immutable"):
        _selector()(tmp_path, "main")


def test_smoke_buildspec_cannot_publish_and_is_selected_with_its_workflow():
    buildspec = (
        WORKFLOWS.parents[1] / "codebuild/bs-tools-facade-smoke.yml"
    ).read_text()
    assert "docker build --pull --file modules/tools/facade/Dockerfile" in buildspec
    assert "docker image inspect tools-facade:pr-smoke" in buildspec
    assert "docker push" not in buildspec
    assert "aws ecr" not in buildspec
    assert "codebuild/bs-tools-facade-smoke.yml" in _pull_request_paths("tools-ci.yml")
    role_policy = (
        WORKFLOWS.parents[1] / "platform/infra/modules/codebuild/main.tf"
    ).read_text()
    assert 'resource "aws_iam_role_policy" "gateway_pr"' in role_policy
    assert 'Sid       = "DenyOtherApis"' in role_policy


def test_smoke_buildspec_runs_without_a_daemon_or_publish_credentials(tmp_path):
    buildspec = (
        WORKFLOWS.parents[1] / "codebuild/bs-tools-facade-smoke.yml"
    ).read_text()
    shell = textwrap.dedent(buildspec.split("      - |\n", 1)[1])
    dockerfile = tmp_path / "modules/tools/facade/Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("FROM scratch\n")
    binary = tmp_path / "bin/docker"
    binary.parent.mkdir()
    binary.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_CALLS"\n')
    binary.chmod(0o755)
    calls = tmp_path / "docker-calls"
    environment = os.environ | {
        "PATH": str(binary.parent) + os.pathsep + os.environ["PATH"],
        "DOCKER_CALLS": str(calls),
        "ADP_SOURCE_SHA": "a" * 40,
    }
    subprocess.run(["bash", "-c", shell], cwd=tmp_path, env=environment, check=True)
    invoked = calls.read_text().splitlines()
    assert len(invoked) == 2
    assert invoked[0].startswith(
        "build --pull --file modules/tools/facade/Dockerfile --tag tools-facade:pr-smoke ."
    )
    assert invoked[1].startswith("image inspect tools-facade:pr-smoke")
    calls.unlink()
    result = subprocess.run(
        ["bash", "-c", shell],
        cwd=tmp_path,
        env=environment | {"ADP_SOURCE_SHA": "main"},
        check=False,
    )
    assert result.returncode != 0
    assert not calls.exists()


def test_gateway_source_still_runs_gateway_but_not_tools_ci():
    changed_file = "modules/gateway/src/internal/tools_authorize.py"
    assert _selected(_pull_request_paths("gateway-ci.yml"), changed_file)
    assert not _selected(_pull_request_paths("tools-ci.yml"), changed_file)


def test_identity_proof_repair_scope_selects_real_tools_checks():
    root = WORKFLOWS.parents[1]
    candidate = json.loads((root / "docs/tools/atlassian-mcp/repair-scope-8446.json").read_text())
    paths = candidate["repair_paths"]
    assert candidate["status"].startswith("candidate-only")
    assert candidate["workflow_allowlist"] == ["gateway-deploy.yml"]
    assert paths == sorted(set(paths))
    for path in paths:
        assert (root / path).is_file(), path
        assert _selected(_pull_request_paths("tools-ci.yml"), path), path
    source = (WORKFLOWS / "tools-ci.yml").read_text()
    assert "python -m pytest -q tests/e2e/tools" in source
    for path in (
        "modules/gateway/tests/agentauth/test_operations_repair.py",
        "modules/gateway/tests/orchestration/test_deployment_workflow_contract.py",
        "modules/gateway/tests/internal/test_tools_effective_policy.py",
    ):
        assert path in source
