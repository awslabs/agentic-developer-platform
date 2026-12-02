"""Reuse images only when Git proves the entire build context is unchanged."""

import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml
from installation import runner
from installation.config import COMPONENTS, Refusal

STAGED_INPUTS = (
    "modules/domain-apps/superplane/pyproject.toml",
    "modules/domain-apps/superplane/auth/superplane_auth/policy.py",
    "modules/domain-apps/superplane/infra/workspaces/outputs.tf",
    "modules/domain-apps/superplane/src/superplane-controller/deploy/crds.yaml",
    "modules/harness/jobs/harness_jobs/facade.py",
    "libs/python/adp-provider-metadata/adp_provider_metadata/identity.py",
    "modules/domain-apps/superplane/releases/build-image.sh",
)


def test_real_git_context_identity_blocks_changed_or_missing_source(
    tmp_path, environment, release, monkeypatch
):
    environment.pop("execution")
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()

    def commit():
        git("add", ".")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "-m",
            "test",
        )
        return git("rev-parse", "HEAD")

    git("init")
    module = repo / "modules/domain-apps/superplane"
    for name in COMPONENTS[:-1]:
        context = module / "src" / name
        context.mkdir(parents=True)
        (context / "Dockerfile").write_text("FROM scratch\n")
    for path in (
        "pyproject.toml",
        "releases/build-image.sh",
        "auth/superplane_auth/policy.py",
        "contracts/superplane_contracts/emission.py",
        "infra/account-factory/account_factory/modes.py",
        "infra/account-provisioning/account_provisioning/creation_runner.py",
        "workspace_bootstrap/superplane_bootstrap/workspace.py",
        "workspace_provisioning/preview.py",
        "infra/workspaces/outputs.tf",
        "executor/superplane_executor/inventory.py",
        "src/superplane-controller/deploy/crds.yaml",
    ):
        target = module / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("reviewed source\n")
    for path in (
        "modules/harness/jobs/harness_jobs/facade.py",
        "libs/python/adp-provider-metadata/adp_provider_metadata/identity.py",
    ):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("reviewed source\n")
    built = commit()
    (module / "installer.txt").write_text("installer-only correction")
    release["source_revision"] = commit()
    for name in COMPONENTS[:-1]:
        release["image_sources"][name]["source_revision"] = built
    output = tmp_path / "output"
    output.mkdir()
    installer = runner.Installer(environment, release, output)
    monkeypatch.setattr(runner, "MODULE", module)
    installer.verify_image_sources()
    assert len(installer.receipt["reused_image_sources"]) == 3
    assert (
        len(
            installer.receipt["reused_image_sources"]["superplane-api"][
                "build_input_trees"
            ]
        )
        == 14
    )
    (module / "src/superplane-api/Dockerfile").write_text("FROM changed\n")
    release["source_revision"] = commit()
    with pytest.raises(Refusal, match="build input differs"):
        installer.verify_image_sources()
    release["image_sources"]["superplane-api"]["source_revision"] = "f" * 40
    with pytest.raises(Refusal, match="git failed"):
        installer.verify_image_sources()


@pytest.mark.parametrize("path", STAGED_INPUTS)
def test_api_reuse_refuses_modified_staged_dependency(
    path, tmp_path, environment, release, monkeypatch
):
    environment.pop("execution")
    repo = tmp_path / "repo"
    repo.mkdir()
    module = repo / "modules/domain-apps/superplane"
    for directory in (
        "src/superplane-api",
        "auth",
        "infra/workspaces",
        "executor",
        "workspace_bootstrap",
        "workspace_provisioning",
        "contracts",
        "infra/account-factory",
        "infra/account-provisioning",
        "src/superplane-controller/deploy",
        "releases",
    ):
        (module / directory).mkdir(parents=True, exist_ok=True)
        (module / directory / "source.txt").write_text("original\n")
    for directory in ("modules/harness/jobs", "libs/python/adp-provider-metadata"):
        (repo / directory).mkdir(parents=True)
        (repo / directory / "source.txt").write_text("original\n")
    for source in STAGED_INPUTS:
        target = repo / source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original\n")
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

    built = commit()
    target = repo / path
    target.write_text("changed\n")
    release["source_revision"] = commit()
    for source in release["image_sources"].values():
        source["source_revision"] = release["source_revision"]
    release["image_sources"]["superplane-api"]["source_revision"] = built
    installer = runner.Installer(environment, release, tmp_path / "output")
    monkeypatch.setattr(runner, "MODULE", module)
    with pytest.raises(Refusal, match="Image build input differs.*superplane-api"):
        installer.verify_image_sources()
    if path.endswith("/pyproject.toml"):
        script = (
            Path(__file__).resolve().parents[5]
            / ".github/scripts/superplane_release_scope.py"
        )
        spec = importlib.util.spec_from_file_location("release_scope", script)
        scope = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scope)
        (module / "releases/superplane.lock.yaml").write_text(yaml.safe_dump(release))
        monkeypatch.chdir(repo)
        assert scope.select([path]) == ["api", "domain"]
        assert "api" not in scope.incompatible_images(built)
        assert "api" in scope.incompatible_images(release["source_revision"])
