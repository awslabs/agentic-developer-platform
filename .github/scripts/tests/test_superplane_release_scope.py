"""Exercise the main-push selector with real git history and workflow wiring."""

import importlib.util
import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/superplane_release_scope.py"
WORKFLOW = ROOT / ".github/workflows/superplane-k8s-deploy.yml"
spec = importlib.util.spec_from_file_location("superplane_release_scope", SCRIPT)
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (
            ["modules/domain-apps/superplane/src/superplane-api/app.py"],
            ["api", "domain"],
        ),
        (
            ["modules/domain-apps/superplane/src/superplane-controller/main.go"],
            ["controller", "domain"],
        ),
        (
            ["modules/domain-apps/superplane/src/superplane-platform-monitor/main.go"],
            ["domain", "monitor"],
        ),
        (
            ["modules/domain-apps/superplane/agent/skills/skypilot/SKILL.md"],
            ["domain", "worker"],
        ),
        (
            ["modules/domain-apps/superplane/migrations/job.yaml"],
            ["api", "domain", "migrations", "skypilot"],
        ),
        (["modules/agent-factory/agent-worker-image/Dockerfile"], ["worker"]),
        (["modules/gateway/cli/adp-superplane.py"], ["cli"]),
        (["modules/gateway/src/domain_proxy/superplane.py"], ["gateway"]),
        (["libs/python/adp-common/src/contract.py"], ["api", "domain"]),
        ([".github/workflows/superplane-api-build.yml"], ["api", "domain"]),
        ([".github/workflows/superplane-migrate.yml"], ["domain"]),
        (
            ["modules/domain-apps/superplane/executor/main.py"],
            ["api", "domain", "executor", "paid-worker"],
        ),
        (
            [".github/workflows/superplane-paid-worker-build.yml"],
            ["domain", "paid-worker"],
        ),
        (["modules/domain-apps/superplane/tests/test_lock.py"], []),
        (["modules/domain-apps/superplane/src/superplane-api/tests/test_api.py"], []),
        (["modules/domain-apps/superplane/releases/OPERATOR-SOURCE.md"], []),
        (["modules/domain-apps/superplane/agent/skills/skypilot/README.md"], []),
        (
            ["modules/domain-apps/superplane/infra/scripts/skypilot_release.py"],
            ["domain", "skypilot"],
        ),
        (
            ["modules/domain-apps/superplane/images/skypilot/Dockerfile"],
            ["domain", "skypilot"],
        ),
        (["docs/superplane.md", "modules/domain-apps/superplane/README.md"], []),
        ([".github/workflows/superplane-domain-ci.yml"], []),
    ],
)
def test_select_changed_consumers(paths, expected):
    assert scope.select(paths) == expected


def test_rebuilds_only_images_without_compatible_build_inputs(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    module = repo / "modules/domain-apps/superplane"
    for path in (
        "src/superplane-api/Dockerfile",
        "src/superplane-controller/Dockerfile",
        "src/superplane-platform-monitor/Dockerfile",
        "releases/build-image.sh",
    ):
        target = module / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("reviewed\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def commit():
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.test",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        return subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
        ).strip()

    prior = commit()
    (module / "installation").mkdir()
    (module / "installation/release.txt").write_text("update\n")
    current = commit()
    sources = {
        "superplane-api": {"source_revision": prior},
        "superplane-controller": {"source_revision": prior},
        "superplane-platform-monitor": {"source_revision": prior},
        "superplane-executor": {},
    }
    lock = {
        "images": {name: "sha256:" + "a" * 64 for name in sources},
        "image_sources": sources,
    }
    (module / "releases/superplane.lock.yaml").write_text(yaml.safe_dump(lock))
    monkeypatch.chdir(repo)
    assert scope.incompatible_images(current) == {
        "api",
        "executor",
        "paid-worker",
        "skypilot",
    }
    for source in sources.values():
        source["source_revision"] = current
    (module / "releases/superplane.lock.yaml").write_text(yaml.safe_dump(lock))
    assert scope.incompatible_images(current) == {"paid-worker", "skypilot"}


def test_entire_push_and_excluded_events(tmp_path):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repository).decode().strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repository / "docs").mkdir()
    (repository / "docs/note.md").write_text("initial")
    git("add", ".")
    git("commit", "-qm", "baseline")
    before = git("rev-parse", "HEAD")
    (repository / "docs/note.md").write_text("updated")
    git("commit", "-qam", "docs")
    docs_head = git("rev-parse", "HEAD")
    asset = repository / "modules/domain-apps/superplane/agent/skills/skypilot/SKILL.md"
    asset.parent.mkdir(parents=True)
    asset.write_text("skill")
    git("add", ".")
    git("commit", "-qm", "skill")
    head = git("rev-parse", "HEAD")
    output = tmp_path / "output"
    env = dict(
        os.environ,
        RELEASE_EVENT="push",
        RELEASE_REF="refs/heads/main",
        RELEASE_BEFORE=before,
        RELEASE_SHA=head,
        GITHUB_OUTPUT=str(output),
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=repository,
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values == {
        "selected": "true",
        "components": json.dumps(["domain", "worker"]),
        "source_sha": head,
        "environment": "dev",
    }
    output.unlink()
    docs_result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=repository,
        env=dict(env, RELEASE_SHA=docs_head),
        capture_output=True,
        check=False,
    )
    assert docs_result.returncode == 0, docs_result.stderr.decode()
    assert "selected=false" in output.read_text()
    output.unlink()
    for event, ref in (
        ("pull_request", "refs/heads/main"),
        ("push", "refs/heads/staging"),
    ):
        rejected = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=repository,
            env=dict(env, RELEASE_EVENT=event, RELEASE_REF=ref),
            capture_output=True,
            check=False,
        )
        assert rejected.returncode != 0
        assert not output.exists()
    for invalid_before in ("0" * 40, "not-a-commit"):
        rejected = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=repository,
            env=dict(env, RELEASE_BEFORE=invalid_before),
            capture_output=True,
            check=False,
        )
        assert rejected.returncode != 0
        assert not output.exists()


def test_docs_only_push_does_not_select():
    assert (
        scope.select(
            ["docs/superplane.md", "modules/domain-apps/superplane/tests/test_lock.py"]
        )
        == []
    )


def test_workflow_only_main_pushes_select_and_manual_deployment_is_preserved():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    assert triggers["push"]["branches"] == ["main"]
    assert "pull_request" not in triggers
    assert "workflow_dispatch" in triggers
    assert "paths" not in triggers["push"]
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert "workflow_dispatch" in workflow["jobs"]["deploy"]["if"]
    assert "refs/heads/main" in workflow["jobs"]["select-release"]["if"]


@pytest.mark.parametrize(
    ("component", "source_path", "expected_builds"),
    [
        ("api", "modules/domain-apps/superplane/src/superplane-api/app.py", {"api"}),
        (
            "controller",
            "modules/domain-apps/superplane/src/superplane-controller/main.go",
            {"controller"},
        ),
        (
            "monitor",
            "modules/domain-apps/superplane/src/superplane-platform-monitor/main.go",
            {"monitor"},
        ),
        (
            "executor",
            "modules/domain-apps/superplane/executor/main.py",
            {"api", "executor", "paid-worker"},
        ),
        (
            "paid-worker",
            ".github/workflows/superplane-paid-worker-build.yml",
            {"paid-worker"},
        ),
    ],
)
def test_selected_builds_wait_for_existing_ci_and_do_not_duplicate_push_builds(
    component, source_path, expected_builds
):
    selected = scope.select([source_path])
    assert component in selected
    assert set(selected) & set(scope.BUILD_COMPONENTS) == expected_builds
    coordinator = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert coordinator["jobs"]["checks"]["needs"] == "select-release"
    assert (
        coordinator["jobs"]["checks"]["uses"]
        == "./.github/workflows/superplane-domain-ci.yml"
    )
    job = coordinator["jobs"][f"build-{component}"]
    assert job["needs"] == ["select-release", "checks"]
    assert job["uses"] == f"./.github/workflows/superplane-{component}-build.yml"
    assert job["with"]["coordinated"] == "true"
    assert "source_sha == github.sha" in job["if"]
    assert "environment == 'dev'" in job["if"]
    assert f"'{component}'" in job["if"]
    builder = yaml.load((ROOT / job["uses"]).read_text(), Loader=yaml.BaseLoader)
    assert builder["on"]["workflow_call"]["inputs"]["coordinated"]["required"] == "true"
    assert builder["on"]["workflow_dispatch"] is not None
    assert "workflow_dispatch" in builder["jobs"]["build"]["if"]
    assert "inputs.coordinated == true" in builder["jobs"]["build"]["if"]


def test_dispatch_only_builds_require_protected_configuration_on_automatic_release():
    executor = yaml.load(
        (ROOT / ".github/workflows/superplane-executor-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    paid = yaml.load(
        (ROOT / ".github/workflows/superplane-paid-worker-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    executor_env = next(
        step["env"]
        for step in executor["jobs"]["build"]["steps"]
        if step.get("name") == "Resolve AWS deployment settings"
    )
    paid_env = next(
        step["env"]
        for step in paid["jobs"]["build"]["steps"]
        if step.get("name") == "Resolve AWS deployment settings"
    )
    for environment in (executor_env, paid_env):
        assert "env.ADP_ACCOUNT_ID" in (
            environment.get("CONFIG_ACCOUNT_ID")
            or environment.get("CONFIG_BUILD_ACCOUNT")
        )
        assert "env.ADP_SUPERPLANE_PYTHON_IMAGE" in (
            environment.get("CONFIG_PYTHON_IMAGE") or ""
        )
    assert "env.ADP_SUPERPLANE_EXECUTOR_PROJECT" in executor_env["CONFIG_PROJECT_NAME"]
    assert "env.ADP_STATE_BUCKET" in executor_env["CONFIG_STATE_BUCKET"]
    assert '--source-sha "$GITHUB_SHA"' in paid["jobs"]["build"]["steps"][-2]["run"]


@pytest.mark.parametrize("build", ["executor", "paid-worker"])
def test_missing_aws_build_configuration_fails_before_dispatch(build):
    workflow = yaml.load(
        (ROOT / f".github/workflows/superplane-{build}-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["build"]["steps"]
    guard = next(
        step
        for step in steps
        if step.get("name") == "Require existing scoped build configuration"
    )
    config_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Resolve AWS deployment settings"
    )
    dispatch_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("uses") == "./.github/actions/codebuild-run"
        or "build_paid_worker.py" in step.get("run", "")
    )
    assert config_index < steps.index(guard) < dispatch_index
    values = dict(
        os.environ,
        ACCOUNT_ID="111122223333",
        AWS_REGION="us-east-1",
        PROJECT_NAME="existing-executor-builder",
        STATE_BUCKET="existing-versioned-bucket",
        BUILD_ACCOUNT="111122223333",
        BUILD_REGION="us-east-1",
        BUILD_ENVIRONMENT="dev",
        BUILD_COORDINATED="true",
        PYTHON_IMAGE="registry.example.invalid/python@sha256:" + "f" * 64,
    )
    script = guard["run"].replace("${{ inputs.coordinated }}", "true")
    accepted = subprocess.run(
        ["bash", "-c", script], env=values, capture_output=True, check=False
    )
    assert accepted.returncode == 0, accepted.stderr.decode()
    missing = "ACCOUNT_ID" if build == "executor" else "BUILD_ACCOUNT"
    refused = subprocess.run(
        ["bash", "-c", script],
        env=dict(values, **{missing: ""}),
        capture_output=True,
        check=False,
    )
    assert refused.returncode != 0
    assert b"missing or invalid" in refused.stderr


@pytest.mark.parametrize(
    "relative",
    [
        "agent/skills/skypilot/SKILL.md",
        "agent/personas/superplane-operator.md",
        "agent/package-manifest.json",
    ],
)
def test_domain_package_push_reaches_one_worker_delivery(relative):
    path = scope.MODULE + relative
    assert scope.select([path]) == ["domain", "worker"]
    workflow = yaml.load(
        (ROOT / ".github/workflows/agent-worker-image.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    for event in ("push", "pull_request"):
        matched = False
        for pattern in workflow["on"][event]["paths"]:
            if fnmatch.fnmatchcase(path, pattern.lstrip("!")):
                matched = not pattern.startswith("!")
        assert matched
    assert workflow["on"]["push"]["branches"] == ["main"]
    build = workflow["jobs"]["build"]
    assert any(
        "SUPERPLANE_DOMAIN_ASSETS,value=true"
        in step.get("with", {}).get("environment_variables", "")
        for step in build["steps"]
    )
    assert workflow["jobs"]["deploy"]["needs"] == "build"
    coordinator = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert not any(
        "rollout-worker-image.py" in step.get("run", "")
        for job in coordinator.values()
        for step in job.get("steps", [])
    )


def test_privileged_coordinator_checks_source_and_identity_before_setup():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for name in (
        "release-artifact",
        "delivery-gate",
        "migration-preflight",
        "automatic-domain-release",
    ):
        job = jobs[name]
        assert "github.ref == 'refs/heads/main'" in job["if"]
        steps = job["steps"]
        ancestry = next(
            index
            for index, step in enumerate(steps)
            if "git merge-base --is-ancestor HEAD FETCH_HEAD" in step.get("run", "")
        )
        identity = next(
            index
            for index, step in enumerate(steps)
            if step.get("uses", "").startswith("./.github/actions/trusted-")
            or step.get("uses") == "./.github/actions/aws-workflow-config"
        )
        setup = next(
            index
            for index, step in enumerate(steps)
            if "setup-python@" in step.get("uses", "")
        )
        assert ancestry < identity < setup


def test_failed_job_rerun_uses_successful_producer_artifact_ids():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    retained = {}
    for producer in ("release-artifact", "delivery-gate", "migration-preflight"):
        job = jobs[producer]
        upload = next(
            step
            for step in job["steps"]
            if step.get("uses") == "actions/upload-artifact@v4"
        )
        assert (
            job["outputs"]["artifact_id"]
            == "${{ steps." + upload["id"] + ".outputs.artifact-id }}"
        )
        retained["${{ needs." + producer + ".outputs.artifact_id }}"] = (
            producer + "-attempt-1-id"
        )
    for consumer in (
        "verify-release-artifact",
        "delivery-gate",
        "migration-preflight",
        "automatic-domain-release",
    ):
        for step in jobs[consumer]["steps"]:
            if step.get("uses") == "actions/download-artifact@v4":
                assert "name" not in step["with"]
                assert step["with"]["merge-multiple"] is True
                assert retained[step["with"]["artifact-ids"]].endswith("attempt-1-id")
