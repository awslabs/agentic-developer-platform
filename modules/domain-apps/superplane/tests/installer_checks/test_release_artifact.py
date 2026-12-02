"""Compose a private release lock from the real installer and registry contracts."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from installation.config import Refusal
from installation.runner import Commands
from releases import release_artifact

ROOT = Path(__file__).resolve().parents[5]
WORKFLOW = ROOT / ".github/workflows/superplane-k8s-deploy.yml"


def test_selected_skypilot_source_refuses_retaining_unbuilt_runtime(
    release, environment
):
    with pytest.raises(Refusal, match="Build result differs.*skypilot"):
        release_artifact.assemble(
            release,
            "a" * 40,
            ["domain", "skypilot"],
            {name: "skipped" for name in release_artifact.COMPONENTS},
            environment["account_id"],
            environment["region"],
            None,
            None,
            None,
        )


@pytest.fixture
def fixed_release_push(tmp_path, release, environment):
    repo = tmp_path / "repo"
    repo.mkdir()
    module = repo / "modules/domain-apps/superplane"
    paths = (
        "src/superplane-api/Dockerfile",
        "src/superplane-controller/Dockerfile",
        "src/superplane-platform-monitor/Dockerfile",
        "src/superplane-executor/Dockerfile",
        "images/skypilot/Dockerfile",
        "releases/build-image.sh",
    )
    for path in paths:
        target = module / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture build input\n")
    docs = repo / "docs/note.md"
    docs.parent.mkdir()
    docs.write_text("baseline\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git_env = dict(
        os.environ,
        GIT_AUTHOR_DATE="2020-01-01T00:00:00+0000",
        GIT_COMMITTER_DATE="2020-01-01T00:00:00+0000",
    )

    def commit(message):
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "-qm",
                message,
            ],
            cwd=repo,
            env=git_env,
            check=True,
        )
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()

    previous = commit("baseline")
    (module / "src/superplane-api/Dockerfile").write_text("changed API build\n")
    asset = module / "agent/skills/skypilot/SKILL.md"
    asset.parent.mkdir(parents=True)
    asset.write_text("changed worker skill\n")
    docs.write_text("documentation changed\n")
    source = commit("main push with API, asset, and docs")
    for name in ("superplane-controller", "superplane-platform-monitor"):
        release["image_sources"][name]["source_revision"] = previous
    release["image_sources"]["superplane-api"]["source_revision"] = previous
    release["image_sources"]["skypilot-api"]["source_revision"] = previous
    release["image_sources"]["superplane-executor"]["source_revision"] = source
    release["image_sources"]["superplane-paid-worker"] = {
        **release["image_sources"]["superplane-executor"],
        "repository": "adp-superplane-paid-worker",
        "ecr_repository": "adp-superplane-paid-worker",
    }
    release["image_sources"]["superplane-api"]["ecr_repository"] = "adp-superplane-api"
    entries = {}
    for name, image_source in release["image_sources"].items():
        config = {
            "architecture": "amd64",
            "os": "linux",
            "config": {
                "Labels": {
                    "org.opencontainers.image.revision": image_source["source_revision"]
                }
            },
        }
        if name == "superplane-api":
            config["config"]["Labels"]["org.opencontainers.image.revision"] = source
        body = json.dumps(config).encode()
        config_digest = "sha256:" + hashlib.sha256(body).hexdigest()
        manifest = json.dumps({"config": {"digest": config_digest}})
        image_digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
        entries[name] = (body, manifest, config_digest, image_digest)
        if name != "superplane-api":
            release["images"][name] = image_digest
    release["images"]["superplane-api"] = "sha256:" + "a" * 64
    (module / "releases/superplane.lock.yaml").write_text(yaml.safe_dump(release))
    return repo, module, release, environment, previous, source, entries


@pytest.mark.parametrize("component", ["api", "controller"])
@pytest.mark.parametrize("paid_image", ["missing", "older"])
def test_component_only_release_builds_exact_native_paid_worker(
    fixed_release_push, monkeypatch, component, paid_image
):
    from installation import paid_worker
    from .test_paid_worker import native

    repo, module, base, environment, previous, source, _ = fixed_release_push
    environment, base = native.__wrapped__(environment, base)
    for name in ("superplane-controller", "superplane-paid-worker"):
        base["image_sources"][name]["ecr_repository"] = "adp-" + name
    base["image_sources"]["superplane-paid-worker"]["source_revision"] = previous
    if paid_image == "missing":
        base["images"].pop("superplane-paid-worker")
        base["pending_images"]["superplane-paid-worker"] = base["image_sources"].pop(
            "superplane-paid-worker"
        )
    (module / "releases/superplane.lock.yaml").write_text(yaml.safe_dump(base))
    spec = importlib.util.spec_from_file_location(
        "release_scope", ROOT / ".github/scripts/superplane_release_scope.py"
    )
    scope = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scope)
    monkeypatch.chdir(repo)
    selected = sorted(
        set(
            scope.select(
                [
                    f"modules/domain-apps/superplane/src/superplane-{component}/changed.py"
                ]
            )
        )
        | scope.incompatible_images(source)
    )
    assert "paid-worker" in selected
    observed = []

    class Registry:
        def verify(self, name, image_source, expected_digest=None):
            observed.append(name)
            if name == "superplane-paid-worker":
                assert image_source["source_revision"] == source
                assert expected_digest is None
            return expected_digest or "sha256:" + "b" * 64

    outcomes = {
        name: "success" if name in selected else "skipped"
        for name in release_artifact.COMPONENTS
    }
    lock, _ = release_artifact.assemble(
        base,
        source,
        selected,
        outcomes,
        environment["account_id"],
        environment["region"],
        Registry(),
        Commands(),
        module,
    )
    paid_worker.validate(environment, lock)
    assert "superplane-paid-worker" in observed
    assert lock["images"]["superplane-paid-worker"] == "sha256:" + "b" * 64
    assert lock["image_sources"]["superplane-paid-worker"]["source_revision"] == source
    assert "superplane-paid-worker" not in lock["pending_images"]


def test_fixed_main_event_selects_and_verifies_one_compatible_artifact(
    fixed_release_push, tmp_path, monkeypatch
):
    repo, module, base, environment, previous, source, entries = fixed_release_push
    output = tmp_path / "selected"
    event = dict(
        os.environ,
        RELEASE_EVENT="push",
        RELEASE_REF="refs/heads/main",
        RELEASE_BEFORE=previous,
        RELEASE_SHA=source,
        GITHUB_OUTPUT=str(output),
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / ".github/scripts/superplane_release_scope.py")],
        cwd=repo,
        env=event,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    selection = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert selection["selected"] == "true"
    assert selection["source_sha"] == source
    assert selection["environment"] == "dev"
    selected = json.loads(selection["components"])
    assert selected == ["api", "domain", "worker"]

    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]
    assert workflow["build-api"]["needs"] == ["select-release", "checks"]
    assert workflow["release-artifact"]["needs"] == [
        "select-release",
        "checks",
        "build-api",
        "build-controller",
        "build-monitor",
        "build-executor",
        "build-paid-worker",
        "build-skypilot",
    ]
    assert workflow["verify-release-artifact"]["needs"] == [
        "select-release",
        "release-artifact",
    ]
    assert "workflow_dispatch" in workflow["deploy"]["if"]

    registry = release_artifact.Registry(
        environment["account_id"], environment["region"]
    )
    checked = []
    repositories = {
        image_source["repository"]: name
        for name, image_source in base["image_sources"].items()
    }

    def aws(*args):
        name = repositories[args[args.index("--repository-name") + 1]]
        body, manifest, config_digest, image_digest = entries[name]
        if args[1] == "describe-images":
            requested = args[-1]
            checked.append((name, requested))
            assert requested == (
                "imageTag=" + source
                if name == "superplane-api"
                else "imageDigest=" + image_digest
            )
            return {
                "imageDetails": [
                    {
                        "registryId": environment["account_id"],
                        "repositoryName": args[args.index("--repository-name") + 1],
                        "imageDigest": image_digest,
                        "imageTags": [
                            source
                            if name == "superplane-api"
                            else base["image_sources"][name]["source_revision"]
                        ],
                    }
                ]
            }
        if args[1] == "batch-get-image":
            assert args[-1] == "imageDigest=" + image_digest
            return {"images": [{"imageManifest": manifest}], "failures": []}
        assert args[1] == "get-download-url-for-layer" and args[-1] == config_digest
        return {"downloadUrl": "https://registry.example.test/" + name}

    def download(url, **kwargs):
        name = url.rsplit("/", 1)[-1]
        body = entries[name][0]
        return SimpleNamespace(
            status_code=200, content=body, json=lambda: json.loads(body)
        )

    monkeypatch.setattr(registry, "aws", aws)
    monkeypatch.setattr(release_artifact.httpx, "get", download)
    outcomes = {
        name: "success" if name in selected else "skipped"
        for name in release_artifact.COMPONENTS
    }
    with pytest.raises(Refusal, match="Build result differs.*api"):
        release_artifact.assemble(
            base,
            source,
            selected,
            {**outcomes, "api": "failure"},
            environment["account_id"],
            environment["region"],
            registry,
            Commands(),
            module,
        )
    assert not checked
    lock, receipt = release_artifact.assemble(
        base,
        source,
        selected,
        outcomes,
        environment["account_id"],
        environment["region"],
        registry,
        Commands(),
        module,
    )
    assert {name for name, _ in checked} == set(lock["images"])
    assert {name for name, request in checked if request == "imageTag=" + source} == {
        "superplane-api"
    }
    assert {name for name in receipt["reused_image_sources"]} == {
        "superplane-controller",
        "superplane-platform-monitor",
    }
    assert lock["images"]["superplane-api"] == entries["superplane-api"][3]
    assert lock["images"]["superplane-api"] != base["images"]["superplane-api"]
    directory = tmp_path / "artifact"
    directory.mkdir()
    raw = yaml.safe_dump(lock, sort_keys=False).encode()
    (directory / "release.lock.yaml").write_bytes(raw)
    receipt["lock_sha256"] = hashlib.sha256(raw).hexdigest()
    (directory / "receipt.json").write_text(json.dumps(receipt))
    assert (
        release_artifact.verify_files(directory, source, receipt["lock_sha256"]) == lock
    )
    with pytest.raises(Refusal, match="Release artifact differs"):
        release_artifact.verify_files(directory, previous, receipt["lock_sha256"])
    with pytest.raises(Refusal, match="Release artifact differs"):
        release_artifact.verify_files(directory, source, "0" * 64)


@pytest.mark.parametrize("include_skypilot", [False, True])
def test_same_run_artifact_retains_compatible_old_images(
    tmp_path, release, environment, include_skypilot
):
    repo = tmp_path / "repo"
    module = repo / "modules/domain-apps/superplane"
    for path in (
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
    (module / "installation/release.txt").write_text("installer-only change\n")
    current = commit()
    for name in ("superplane-controller", "superplane-platform-monitor"):
        release["image_sources"][name]["source_revision"] = prior
    for name in ("superplane-api", "superplane-executor"):
        release["image_sources"][name]["ecr_repository"] = "adp-" + name
    release["pending_images"]["superplane-paid-worker"] = {
        "source_path": "executor",
        "ecr_repository": "adp-superplane-paid-worker",
    }

    class RegistryFixture:
        def verify(self, name, source, expected_digest=None):
            if (
                name == "skypilot-api"
                and include_skypilot
                or name
                in (
                    "superplane-api",
                    "superplane-executor",
                    "superplane-paid-worker",
                )
            ):
                assert source["source_revision"] == current
                assert expected_digest is None
                return "sha256:" + "b" * 64
            assert expected_digest == release["images"][name]
            return expected_digest

    selected = ["api", "executor", "paid-worker", "domain"]
    if include_skypilot:
        selected.append("skypilot")
    outcomes = {
        name: "success" if name in selected else "skipped"
        for name in release_artifact.COMPONENTS
    }
    lock, receipt = release_artifact.assemble(
        release,
        current,
        selected,
        outcomes,
        environment["account_id"],
        environment["region"],
        RegistryFixture(),
        Commands(),
        module,
    )
    assert lock["source_revision"] == current
    if include_skypilot:
        assert lock["images"]["skypilot-api"] == "sha256:" + "b" * 64
        assert lock["image_sources"]["skypilot-api"]["source_revision"] == current
        assert (
            lock["image_sources"]["skypilot-api"]["build_contract"]
            == release_artifact.SKYPILOT_BUILD_CONTRACT
        )
    assert lock["images"]["superplane-api"] == "sha256:" + "b" * 64
    assert lock["image_sources"]["superplane-api"]["source_revision"] == current
    assert "superplane-paid-worker" not in lock["pending_images"]
    assert lock["image_sources"]["superplane-paid-worker"]["source_revision"] == current
    assert lock["image_sources"]["superplane-controller"]["source_revision"] == prior
    assert set(receipt["reused_image_sources"]) == {
        "superplane-controller",
        "superplane-platform-monitor",
    }
    directory = tmp_path / "artifact"
    directory.mkdir()
    raw = yaml.safe_dump(lock, sort_keys=False).encode()
    (directory / "release.lock.yaml").write_bytes(raw)
    receipt["lock_sha256"] = hashlib.sha256(raw).hexdigest()
    (directory / "receipt.json").write_text(json.dumps(receipt))
    assert (
        release_artifact.verify_files(directory, current, receipt["lock_sha256"])
        == lock
    )
    with pytest.raises(Refusal, match="Release artifact differs"):
        release_artifact.verify_files(directory, current, "0" * 64)


@pytest.mark.parametrize("component", ["superplane-api", "skypilot-api"])
def test_registry_verifies_exact_tag_manifest_config_and_labels(monkeypatch, component):
    revision = "a" * 40
    account = "111111111111"
    repository = (
        "adp-superplane-skypilot"
        if component == "skypilot-api"
        else "adp-superplane-api"
    )
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {"org.opencontainers.image.revision": revision}},
    }
    if component == "skypilot-api":
        config["config"]["Labels"].update(
            {
                "com.adp.superplane.skypilot-contract": release_artifact.SKYPILOT_BUILD_CONTRACT,
                "org.opencontainers.image.source": "modules/domain-apps/superplane/images/skypilot",
            }
        )
    body = json.dumps(config).encode()
    config_digest = "sha256:" + hashlib.sha256(body).hexdigest()
    manifest = json.dumps({"config": {"digest": config_digest}})
    image_digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    registry = release_artifact.Registry(account, "us-east-1")

    def aws(*args):
        if args[1] == "describe-images":
            assert args[-1] == "imageTag=" + revision
            return {
                "imageDetails": [
                    {
                        "registryId": account,
                        "repositoryName": repository,
                        "imageDigest": image_digest,
                        "imageTags": [revision],
                    }
                ]
            }
        if args[1] == "batch-get-image":
            assert args[-1] == "imageDigest=" + image_digest
            return {"images": [{"imageManifest": manifest}], "failures": []}
        assert args[1] == "get-download-url-for-layer" and args[-1] == config_digest
        return {"downloadUrl": "https://example.test/config"}

    monkeypatch.setattr(registry, "aws", aws)
    monkeypatch.setattr(
        release_artifact.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=200,
            content=body,
            json=lambda: json.loads(body),
        ),
    )
    source = {"repository": repository, "source_revision": revision}
    if component == "skypilot-api":
        source["build_contract"] = release_artifact.SKYPILOT_BUILD_CONTRACT
    assert registry.verify(component, source) == image_digest
    config["config"]["Labels"]["org.opencontainers.image.revision"] = "b" * 40
    body = json.dumps(config).encode()
    config_digest = "sha256:" + hashlib.sha256(body).hexdigest()
    manifest = json.dumps({"config": {"digest": config_digest}})
    image_digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    with pytest.raises(Refusal, match="OCI provenance"):
        registry.verify(component, source)


@pytest.mark.parametrize(
    ("selected", "outcome"),
    [
        ("api", "failure"),
        ("api", "skipped"),
        ("domain", "success"),
    ],
)
def test_assembly_refuses_incomplete_or_unselected_builds(
    release, environment, tmp_path, selected, outcome
):
    class RegistryFixture:
        def verify(self, *args, **kwargs):
            pytest.fail("build failure must stop before registry verification")

    outcomes = {name: "skipped" for name in release_artifact.COMPONENTS}
    outcomes["api"] = outcome
    with pytest.raises(Refusal, match="Build result differs.*api"):
        release_artifact.assemble(
            release,
            "a" * 40,
            [selected],
            outcomes,
            environment["account_id"],
            environment["region"],
            RegistryFixture(),
            Commands(),
            tmp_path,
        )


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("account", "Registry image identity differs"),
        ("digest", "Registry image identity differs"),
        ("tag", "Registry does not bind image"),
        ("manifest", "Registry manifest digest differs"),
        ("config", "Registry image config digest differs"),
        ("revision", "Image OCI provenance does not match"),
    ],
)
def test_registry_refuses_unverified_image_transport(monkeypatch, mutation, error):
    revision = "a" * 40
    account = "111111111111"
    repository = "adp-superplane-api"
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {"org.opencontainers.image.revision": revision}},
    }
    if mutation == "revision":
        config["config"]["Labels"]["org.opencontainers.image.revision"] = "b" * 40
    body = json.dumps(config).encode()
    config_digest = "sha256:" + hashlib.sha256(body).hexdigest()
    manifest = json.dumps({"config": {"digest": config_digest}})
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    registry = release_artifact.Registry(account, "us-east-1")

    def aws(*args):
        if args[1] == "describe-images":
            assert args[-1] == "imageDigest=" + digest
            return {
                "imageDetails": [
                    {
                        "registryId": "222222222222"
                        if mutation == "account"
                        else account,
                        "repositoryName": repository,
                        "imageDigest": "sha256:" + "b" * 64
                        if mutation == "digest"
                        else digest,
                        "imageTags": ["b" * 40 if mutation == "tag" else revision],
                    }
                ]
            }
        if args[1] == "batch-get-image":
            assert args[-1] == "imageDigest=" + digest
            return {
                "images": [
                    {
                        "imageManifest": manifest + " "
                        if mutation == "manifest"
                        else manifest
                    }
                ],
                "failures": [],
            }
        assert args[1] == "get-download-url-for-layer"
        assert args[-1] == config_digest
        return {"downloadUrl": "https://example.test/config"}

    monkeypatch.setattr(registry, "aws", aws)
    monkeypatch.setattr(
        release_artifact.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=200,
            content=body + b" " if mutation == "config" else body,
            json=lambda: json.loads(body),
        ),
    )
    source = {"repository": repository, "source_revision": revision}
    with pytest.raises(Refusal, match=error):
        registry.verify("superplane-api", source, digest)


def test_assembly_refuses_retained_image_with_changed_build_inputs(
    tmp_path, release, environment
):
    repo = tmp_path / "repo"
    module = repo / "modules/domain-apps/superplane"
    dockerfile = module / "src/superplane-controller/Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("original\n")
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
    dockerfile.write_text("changed\n")
    current = commit()
    release["image_sources"]["superplane-controller"]["source_revision"] = prior

    class RegistryFixture:
        def verify(self, *args, **kwargs):
            pytest.fail("incompatible retained image must stop before registry reads")

    with pytest.raises(
        Refusal, match="Image build input differs.*superplane-controller"
    ):
        release_artifact.assemble(
            release,
            current,
            ["domain"],
            {name: "skipped" for name in release_artifact.COMPONENTS},
            environment["account_id"],
            environment["region"],
            RegistryFixture(),
            Commands(),
            module,
        )


@pytest.mark.parametrize("mutation", ["lock", "receipt", "source", "digest"])
def test_consumer_refuses_altered_lock_or_receipt(tmp_path, release, mutation):
    directory = tmp_path / "artifact"
    directory.mkdir()
    lock_path = directory / "release.lock.yaml"
    receipt_path = directory / "receipt.json"
    lock_path.write_text(yaml.safe_dump(release))
    expected = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    receipt = {
        "version": 1,
        "environment": "dev",
        "source_revision": "a" * 40,
        "images": release["images"],
        "lock_sha256": expected,
    }
    if mutation == "lock":
        lock_path.write_text(lock_path.read_text() + "\n")
    elif mutation == "receipt":
        receipt["images"] = {}
    elif mutation == "source":
        receipt["source_revision"] = "b" * 40
    else:
        receipt["lock_sha256"] = "b" * 64
    receipt_path.write_text(json.dumps(receipt))
    with pytest.raises(Refusal, match="Release artifact differs"):
        release_artifact.verify_files(directory, "a" * 40, expected)


def test_coordinator_consumes_only_its_successful_same_run_artifact():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assembly = workflow["jobs"]["release-artifact"]
    consumer = workflow["jobs"]["verify-release-artifact"]
    assert set(assembly["needs"]) >= {
        "checks",
        "select-release",
        "build-api",
        "build-controller",
        "build-monitor",
        "build-executor",
        "build-paid-worker",
    }
    assert "needs.checks.result == 'success'" in assembly["if"]
    assert "github.event_name == 'push'" in assembly["if"]
    assert consumer["needs"] == ["select-release", "release-artifact"]
    assert consumer["if"] == "needs.release-artifact.result == 'success'"
    producer = next(
        step
        for step in assembly["steps"]
        if step.get("uses") == "actions/upload-artifact@v4"
    )
    downloader = next(
        step
        for step in consumer["steps"]
        if step.get("uses") == "actions/download-artifact@v4"
    )
    assert (
        downloader["with"]["artifact-ids"]
        == "${{ needs.release-artifact.outputs.artifact_id }}"
    )
    assert (
        assembly["outputs"]["artifact_id"]
        == "${{ steps." + producer["id"] + ".outputs.artifact-id }}"
    )
    assert "github.run_id" in producer["with"]["name"]
    assert "steps.assemble.outputs.lock_sha256" in assembly["outputs"]["lock_sha256"]
    assert any(
        step.get("uses") == "./.github/actions/upload-ci-evidence-s3"
        for step in assembly["steps"]
    )
    verification = next(
        step["run"]
        for step in consumer["steps"]
        if step.get("name") == "Verify release digest, source and environment"
    )
    assert "--expected-sha256" in verification
    assert "needs.release-artifact.outputs.lock_sha256" in verification
    assert "needs.select-release.outputs.source_sha" in verification
