"""Execute the declared buildspecs with stub tooling; no AWS/Docker access."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import _release_path  # noqa: F401
import pytest
import yaml

from releases.resolve_lock import (
    BuildInputs,
    LockError,
    resolve_build_inputs,
    resolved_digest,
)

ROOT = Path(__file__).resolve().parents[4]
RELEASE = Path("modules/domain-apps/superplane/releases")


@pytest.mark.parametrize(
    "component",
    ["superplane-api", "superplane-controller", "superplane-platform-monitor"],
)
def test_first_digest_promotion_preserves_rebuild_inputs(tmp_path, component):
    data = yaml.safe_load((ROOT / RELEASE / "superplane.lock.yaml").read_text())
    data["source_access"]["status"] = "resolved"
    if component in data["images"]:
        data["images"].pop(component)
        data["pending_images"][component] = data["image_sources"].pop(component)
        data["pending_images"][component]["blocked_by"] = "test first publication"
    lock = tmp_path / "lock.yaml"
    lock.write_text(yaml.safe_dump(data))
    first = resolve_build_inputs(component, lock)
    metadata = data["pending_images"].pop(component)
    metadata.pop("blocked_by")
    data["image_sources"][component] = metadata
    data["images"][component] = "sha256:" + "a" * 64
    lock.write_text(yaml.safe_dump(data))
    assert resolve_build_inputs(component, lock) == first
    assert resolved_digest(component, lock) == "sha256:" + "a" * 64

    del data["image_sources"][component]
    lock.write_text(yaml.safe_dump(data))
    with pytest.raises(LockError, match="no build source metadata"):
        resolve_build_inputs(component, lock)


def test_image_cannot_be_pending_and_resolved(tmp_path):
    data = yaml.safe_load((ROOT / RELEASE / "superplane.lock.yaml").read_text())
    data["images"]["superplane-api"] = "sha256:" + "a" * 64
    data["pending_images"]["superplane-api"] = {"blocked_by": "conflicting fixture"}
    lock = tmp_path / "lock.yaml"
    lock.write_text(yaml.safe_dump(data))
    with pytest.raises(LockError, match="both pending and resolved"):
        resolve_build_inputs("superplane-api", lock)


@pytest.mark.parametrize(
    "digest", ["sha256:", "sha256:latest", "sha256:" + "0" * 64, "sha256:" + "g" * 64]
)
def test_malformed_or_placeholder_digest_never_reaches_a_deploy(tmp_path, digest):
    lock = tmp_path / "lock.yaml"
    lock.write_text(
        yaml.safe_dump({"upstream": {"revision": "a" * 40}, "images": {"test": digest}})
    )
    with pytest.raises(LockError):
        resolved_digest("test", lock)


@pytest.mark.parametrize(
    "revision", ["main", "a" * 40 + "\nINJECTED=value", "$(touch bad)"]
)
def test_build_inputs_cannot_inject_workflow_environment(revision):
    with pytest.raises(LockError):
        BuildInputs(
            "superplane-api",
            "https://github.com/aws-innovate/AISuperPlane",
            revision,
            "src/superplane-api",
            "adp-superplane-api",
        ).as_env_lines()


@pytest.mark.parametrize(
    "component,short",
    [
        ("superplane-api", "api"),
        ("superplane-controller", "controller"),
        ("superplane-platform-monitor", "monitor"),
        ("superplane-executor", "executor"),
        ("superplane-paid-worker", "paid-worker"),
    ],
)
@pytest.mark.parametrize(
    "bad_input", [None, "repository", "revision", "source", "context", "tag"]
)
def test_buildspec_runs_only_the_selected_domain_build(
    tmp_path, component, short, bad_input, api_python_image=None
):
    """The build script builds one component from maintained source, and nothing else.

    Updated for U22 (#5326): the build context is now an in-repository directory instead of a
    `releases/source/` staging area with a `.superplane-revision` marker. The marker check is
    replaced by checks on the thing itself — the maintained directory the lock names must
    exist and contain a Dockerfile — which is strictly stronger, because a marker file only
    ever asserted a revision rather than demonstrating the source was present.

    Every `bad_input` variant asserts the script fails *before* touching AWS or Docker, so a
    misconfigured lane cannot push a mislabelled image or authenticate against the wrong
    account as a side effect of finding out it was misconfigured.
    """
    spec_path = RELEASE / "buildspecs" / (short + ".yml")
    if component != "superplane-paid-worker":
        workflow = (
            ROOT / ".github/workflows" / ("superplane-" + short + "-build.yml")
        ).read_text()
        assert str(spec_path) in workflow
    spec = yaml.safe_load((ROOT / spec_path).read_text())
    command = spec["phases"]["build"]["commands"][0]
    script = tmp_path / RELEASE / "build-image.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(ROOT / RELEASE / "build-image.sh", script)
    # The maintained tree, laid out exactly as the transfer placed it: the build context is
    # <module root>/src/<component>, a sibling of releases/ rather than a directory under it.
    source_path = (
        "executor"
        if component in {"superplane-executor", "superplane-paid-worker"}
        else "src/" + component
    )
    context = script.parent.parent / source_path
    context.mkdir(parents=True)
    (context / "Dockerfile").write_text("FROM scratch\n")
    if component == "superplane-api":
        shutil.copytree(
            ROOT / RELEASE.parent / "src/superplane-api/scripts", context / "scripts"
        )
        for package in (
            "auth",
            "contracts",
            "../../harness/jobs",
            "../../../libs/python/adp-provider-metadata",
            "infra/account-factory",
            "infra/account-provisioning",
            "infra/workspaces",
            "workspace_bootstrap",
            "workspace_provisioning",
            "executor",
            "src/superplane-controller/deploy",
        ):
            shutil.copytree(
                ROOT / RELEASE.parent / package,
                script.parent.parent / package,
            )
        shutil.copy(
            ROOT / RELEASE.parent / "pyproject.toml",
            script.parent.parent / "pyproject.toml",
        )
        assert not (context / "vendor").exists()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    trace = tmp_path / "calls"
    for name in ("aws", "docker"):
        stub = bindir / name
        stub.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$0 $*" >> "$BUILD_TRACE"\n'
            'case "$*" in *get-login-password*) echo test-password;; login*) cat >/dev/null;; esac\n'
            'if [ "$1" = build ] && [ "$SOURCE_PATH" = src/superplane-api ]; then\n'
            "  for package in superplane-auth superplane-contracts harness-jobs account-factory account-provisioning superplane-bootstrap workspace-provisioning superplane-executor; do\n"
            '    test -f "modules/domain-apps/superplane/$SOURCE_PATH/vendor/$package/pyproject.toml" || exit 91\n'
            "  done\n"
            "fi\n"
        )
        stub.chmod(0o755)
    adp_commit = "c" * 40
    env = {
        "PATH": str(bindir) + ":" + str(Path(sys.executable).parent) + ":" + os.defpath,
        "BUILD_TRACE": str(trace),
        # Provenance only — the script must not use this to fetch anything.
        "ORIGIN_REPOSITORY": "https://github.com/aws-innovate/AISuperPlane",
        "ORIGIN_REVISION": "a" * 40,
        "SOURCE_PATH": source_path,
        "ECR_REPO": "adp-" + component,
        "ACCOUNT_ID": "111122223333",
        "AWS_REGION": "us-east-1",
        "REGISTRY": "111122223333.dkr.ecr.us-east-1.amazonaws.com",
        # The ADP commit, which is what identifies the built image after the transfer.
        "IMAGE_TAG": adp_commit,
    }
    if component in {"superplane-executor", "superplane-paid-worker"}:
        env["PYTHON_IMAGE"] = "python:3.12-slim@sha256:" + "d" * 64
    if component == "superplane-api" and api_python_image is not None:
        env["PYTHON_IMAGE"] = api_python_image
    if bad_input == "repository":
        env["ECR_REPO"] = "adp-gateway"
    if bad_input == "revision":
        env["ORIGIN_REVISION"] = "not-a-revision"
    if bad_input == "source":
        (context / "Dockerfile").unlink()
    if bad_input == "context":
        # A caller trying to redirect the build at a directory the lock does not name. The
        # script recomputes the context from the module root, so this must be rejected rather
        # than silently honoured — otherwise SOURCE_PATH stops being the source of truth.
        env["SUPERPLANE_SOURCE_DIR"] = "/tmp/somewhere-else"
    if bad_input == "tag":
        env["IMAGE_TAG"] = "latest"
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if bad_input:
        assert result.returncode != 0
        assert not trace.exists(), "invalid inputs must fail before AWS or Docker"
    else:
        assert result.returncode == 0, result.stderr
        if component == "superplane-api":
            for source, package, sentinel in (
                ("auth", "superplane_auth", "policy.py"),
                ("contracts", "superplane_contracts", "emission.py"),
                ("../../harness/jobs", "harness_jobs", "facade.py"),
                ("infra/account-factory", "account_factory", "modes.py"),
                (
                    "infra/account-provisioning",
                    "account_provisioning",
                    "creation_runner.py",
                ),
                ("workspace_bootstrap", "superplane_bootstrap", "workspace.py"),
                (".", "workspace_provisioning", "preview.py"),
                ("executor", "superplane_executor", "inventory.py"),
            ):
                assert (
                    context / "vendor" / package.replace("_", "-") / package / sentinel
                ).read_bytes() == (
                    ROOT / RELEASE.parent / source / package / sentinel
                ).read_bytes()
            assert (
                context
                / "vendor/superplane-bootstrap/superplane_bootstrap/_data/outputs.tf"
            ).read_bytes() == (
                ROOT / RELEASE.parent / "infra/workspaces/outputs.tf"
            ).read_bytes()
            assert (
                context
                / "vendor/workspace-provisioning/workspace_provisioning/_data/crds.yaml"
            ).read_bytes() == (
                ROOT / RELEASE.parent / "src/superplane-controller/deploy/crds.yaml"
            ).read_bytes()
            assert (
                context
                / "vendor/account-factory/account_factory/_data/dependencies.lock.yaml"
            ).read_bytes() == (
                ROOT / RELEASE.parent / "infra/account-factory/dependencies.lock.yaml"
            ).read_bytes()
        calls = trace.read_text()
        # Tagged by the ADP commit; the origin revision rides along as a label. Both are
        # asserted because collapsing them is the regression this guards.
        expected_tag = adp_commit
        if component == "superplane-api" and api_python_image:
            expected_tag += "-py-" + api_python_image.rsplit("@sha256:", 1)[1]
        assert (
            "docker push "
            + env["REGISTRY"]
            + "/"
            + env["ECR_REPO"]
            + ":"
            + expected_tag
            + "\n"
            in calls
        )
        assert "--image-ids imageTag=" + expected_tag + " " in calls
        # The actual build's published tag/labels must satisfy installer inputs.
        from installation.image_provenance import ImageProvenance

        source = {"source_revision": adp_commit}
        labels = {"org.opencontainers.image.revision": adp_commit}
        if component == "superplane-api" and api_python_image:
            source["python_image"] = api_python_image
            labels["org.opencontainers.image.base.name"] = api_python_image
        provenance = ImageProvenance.from_source(component, source)
        provenance.verify_tags([expected_tag])
        provenance.verify_labels(labels)
        assert "org.opencontainers.image.revision=" + adp_commit in calls
        assert "com.adp.superplane.origin.revision=" + "a" * 40 in calls
        assert (
            "org.opencontainers.image.source=modules/domain-apps/superplane/"
            + source_path
            in calls
        )
        if component in {"superplane-executor", "superplane-paid-worker"}:
            build_call = next(
                line for line in calls.splitlines() if "docker build " in line
            )
            target = (
                "paid-worker"
                if component == "superplane-paid-worker"
                else "controller-service"
            )
            assert "--target " + target in build_call
            other = "controller-service" if target == "paid-worker" else "paid-worker"
            assert "--target " + other not in build_call
            assert "--build-arg PYTHON_IMAGE=" + env["PYTHON_IMAGE"] in build_call
            assert build_call.endswith(" ."), (
                "executor needs the repository build context"
            )
        if component == "superplane-api" and api_python_image:
            assert "--build-arg PYTHON_IMAGE=" + api_python_image in calls
            assert "org.opencontainers.image.base.name=" + api_python_image in calls
        # The origin revision must never become the tag: rebuilds from later ADP commits
        # would collide on it, so "which build is running" would stop having an answer.
        assert ":" + "a" * 40 not in calls
        assert all(
            token not in calls
            for token in (
                "terraform",
                "kubectl",
                "adp-gateway",
                "create-project",
                "update-project",
                # The reference snapshot is evidence, not a build input.
                "ai-super-plane",
            )
        )


def test_api_build_watches_every_staged_source_package():
    import fnmatch
    import re

    module = ROOT / RELEASE.parent
    stage = (module / "src/superplane-api/scripts/stage-domain-auth.sh").read_text()
    table = re.search(r"^packages=\((.*?)^\)", stage, re.MULTILINE | re.DOTALL)
    sources = re.findall(r'"([^":]+):', table.group(1))
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/superplane-api-build.yml").read_text()
    )
    paths = workflow.get("on", workflow.get(True))["push"]["paths"]
    assert sources
    for source in sources:
        normalized = (ROOT / RELEASE.parent / source).resolve().relative_to(ROOT)
        assert f"{normalized.as_posix()}/**" in paths
    for source in (
        "libs/python/adp-provider-metadata/adp_provider_metadata/eks.py",
        "libs/python/adp-provider-metadata/stage.py",
        "modules/domain-apps/superplane/workspace_bootstrap/setup.py",
    ):
        matched = False
        for pattern in paths:
            if fnmatch.fnmatchcase(source, pattern.lstrip("!")):
                matched = not pattern.startswith("!")
        assert matched, source


@pytest.mark.parametrize(
    "python_image,invalid",
    [
        ("example.invalid/approved-python@sha256:" + "d" * 64, False),
        ("python:3.12-slim", True),
        ("example.invalid/python@sha256:" + "d" * 63, True),
        ("example.invalid/python@sha256:" + "d" * 64 + "\nOTHER=value", True),
    ],
)
def test_api_selected_python_base_is_forwarded_or_refused_before_aws(
    tmp_path, python_image, invalid
):
    test_buildspec_runs_only_the_selected_domain_build(
        tmp_path,
        "superplane-api",
        "api",
        "python" if invalid else None,
        api_python_image=python_image,
    )


@pytest.mark.parametrize(
    "python_image,accepted",
    [
        ("", True),
        ("example.invalid/python@sha256:" + "d" * 64, True),
        ("python:3.12-slim", False),
        ("example.invalid/python@sha256:" + "d" * 64 + '",type=SECRETS_MANAGER', False),
        ("example.invalid/python@sha256:" + "d" * 64 + "\nOTHER=value", False),
    ],
)
def test_api_workflow_validates_base_before_trusted_build(
    tmp_path, python_image, accepted
):
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/superplane-api-build.yml").read_text()
    )
    steps = workflow["jobs"]["build"]["steps"]
    validation = next(
        i
        for i, step in enumerate(steps)
        if step.get("name", "").startswith("Validate optional Python")
    )
    authorization = next(
        i
        for i, step in enumerate(steps)
        if step.get("uses") == "./.github/actions/aws-workflow-config"
        and step.get("with", {}).get("profile") == "superplane-build"
    )
    assert validation < authorization
    environment_file = tmp_path / "github-env"
    source = "c" * 40
    result = subprocess.run(
        ["bash", "-c", steps[validation]["run"]],
        env={
            "PATH": os.defpath,
            "PYTHON_IMAGE": python_image,
            "BUILD_COMPONENT": "superplane-api",
            "GITHUB_SHA": source,
            "GITHUB_ENV": str(environment_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted
    if accepted:
        expected_tag = source
        if python_image:
            expected_tag += "-py-" + python_image.rsplit("@sha256:", 1)[1]
        assert environment_file.read_text() == "ECR_IMAGE_TAG=" + expected_tag + "\n"
        assert len(expected_tag) <= 128
        reporting = next(
            step["run"]
            for step in steps
            if step.get("name") == "Report produced digest"
        )
        assert "imageTag=${ECR_IMAGE_TAG}" in reporting
    else:
        assert not environment_file.exists()
