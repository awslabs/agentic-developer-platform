"""Automatic migration refuses mismatched releases and absent backups before mutation."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from installation.config import Refusal, validate
from installation import migration_preflight
from . import test_migration_backup


ROOT = Path(__file__).resolve().parents[5]
WORKFLOW = ROOT / ".github/workflows/superplane-k8s-deploy.yml"
SOURCE = "a" * 40


@pytest.fixture
def release_inputs(tmp_path, environment, release, monkeypatch):
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    lock = dict(release, source_revision=SOURCE)
    raw = yaml.safe_dump(lock).encode()
    lock_sha256 = hashlib.sha256(raw).hexdigest()
    (artifact / "release.lock.yaml").write_bytes(raw)
    (artifact / "receipt.json").write_text(
        json.dumps(
            {
                "version": 1,
                "environment": "dev",
                "source_revision": SOURCE,
                "lock_sha256": lock_sha256,
                "images": lock["images"],
            }
        )
    )
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(yaml.safe_dump(environment))
    monkeypatch.setattr(
        migration_preflight.subprocess,
        "check_output",
        lambda *args, **kwargs: SOURCE + "\n",
    )
    monkeypatch.setattr(migration_preflight, "validate", lambda *args, **kwargs: None)
    return artifact, environment_path, lock_sha256, tmp_path / "preflight"


def test_separate_migrations_recheck_protected_backup(release_inputs, monkeypatch):
    artifact, environment, digest, output = release_inputs
    effects = []

    class BackupObserver:
        def __init__(self, selected_environment, lock, directory, **kwargs):
            effects.append("construct")
            assert selected_environment["environment"] == "dev"
            assert lock["source_revision"] == SOURCE
            self.receipt = {}

        def verify_deployment_identity(self):
            effects.append("verify-role")

        def backup_evidence(self):
            effects.append("observe-backup")
            self.receipt["backup_evidence"] = {"identifier": "verified-snapshot"}

    monkeypatch.setattr(migration_preflight, "Installer", BackupObserver)
    result = migration_preflight.prepare(
        artifact,
        environment,
        SOURCE,
        digest,
        ["api", "skypilot"],
        output,
        account=yaml.safe_load(environment.read_text())["account_id"],
        region="us-east-1",
    )
    assert result["applicable"] == ["superplane", "skypilot"]
    assert result["backup_evidence"]["identifier"] == "verified-snapshot"
    assert effects == ["construct", "verify-role", "observe-backup"]
    effects.clear()
    result = migration_preflight.prepare(
        artifact,
        environment,
        SOURCE,
        digest,
        ["worker"],
        output,
        account=yaml.safe_load(environment.read_text())["account_id"],
        region="us-east-1",
    )
    assert result["applicable"] == []
    assert effects == []


def test_exact_release_is_checked_by_real_installation_validator(
    release_inputs, monkeypatch
):
    artifact, environment, digest, output = release_inputs
    monkeypatch.setattr(migration_preflight, "validate", validate)
    result = migration_preflight.prepare(
        artifact,
        environment,
        SOURCE,
        digest,
        ["worker"],
        output,
        account=yaml.safe_load(environment.read_text())["account_id"],
        region="us-east-1",
    )
    assert result["applicable"] == []


@pytest.mark.parametrize("failure", ["valid", "unavailable", "wrong-target", "missing"])
def test_actual_backup_transport_refuses_wrong_target_before_mutation(
    release_inputs, tmp_path, environment, release, monkeypatch, failure
):
    artifact, environment_path, digest, output = release_inputs
    observer, instance, snapshot, calls = (
        test_migration_backup.backup_transport.__wrapped__(
            tmp_path / "observer", environment, release, monkeypatch
        )
    )
    monkeypatch.setattr(observer, "verify_deployment_identity", lambda: None)
    monkeypatch.setattr(
        migration_preflight, "Installer", lambda *args, **kwargs: observer
    )
    if failure == "unavailable":
        snapshot["Status"] = "creating"
    elif failure == "wrong-target":
        snapshot["DbiResourceId"] = "another-database"
    elif failure == "missing":
        environment["database"]["backup_id"] = None
        environment_path.write_text(yaml.safe_dump(environment))

    def check():
        return migration_preflight.prepare(
            artifact,
            environment_path,
            SOURCE,
            digest,
            ["api"],
            output,
            account=environment["account_id"],
            region="us-east-1",
        )

    if failure == "valid":
        assert (
            check()["backup_evidence"]["identifier"] == snapshot["DBSnapshotIdentifier"]
        )
    else:
        with pytest.raises(Refusal, match="backup"):
            check()
    assert "migration" not in observer.receipt
    assert [call[1] for call in calls] == (
        []
        if failure == "missing"
        else ["describe-db-instances", "describe-db-snapshots"]
    )


@pytest.mark.parametrize("failure", ["missing-backup", "wrong-lock", "wrong-source"])
def test_refuses_before_migration_on_missing_backup_or_wrong_artifact(
    release_inputs, monkeypatch, failure
):
    artifact, environment, digest, output = release_inputs
    effects = []

    class BackupObserver:
        def __init__(self, *args, **kwargs):
            self.receipt = {}

        def verify_deployment_identity(self):
            effects.append("verify-role")

        def backup_evidence(self):
            effects.append("observe-backup")
            raise Refusal("A selected database backup is required")

    monkeypatch.setattr(migration_preflight, "Installer", BackupObserver)
    with pytest.raises(Refusal, match="backup|artifact|source|digest|lock"):
        migration_preflight.prepare(
            artifact,
            environment,
            "b" * 40 if failure == "wrong-source" else SOURCE,
            "0" * 64 if failure == "wrong-lock" else digest,
            ["api"],
            output,
            account=yaml.safe_load(environment.read_text())["account_id"],
            region="us-east-1",
        )
    assert effects == (
        ["verify-role", "observe-backup"] if failure == "missing-backup" else []
    )


def test_workflow_preflight_consumes_only_same_run_artifact_after_delivery():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    preflight = jobs["migration-preflight"]
    assert preflight["needs"] == ["select-release", "release-artifact", "delivery-gate"]
    assert "github.event_name == 'push'" in preflight["if"]
    assert "needs.delivery-gate.result == 'success'" in preflight["if"]
    steps = preflight["steps"]
    download = next(
        step for step in steps if step.get("uses") == "actions/download-artifact@v4"
    )
    assert (
        download["with"]["artifact-ids"]
        == "${{ needs.release-artifact.outputs.artifact_id }}"
    )
    assert any("--expected-sha256" in step.get("run", "") for step in steps)
    assert all("kubectl apply" not in step.get("run", "") for step in steps)
    uploaded = next(
        step for step in steps if step.get("uses") == "actions/upload-artifact@v4"
    )
    assert "github.run_id" in uploaded["with"]["name"]
    assert uploaded["with"]["path"].endswith("migration-preflight.json")


@pytest.mark.parametrize("change", ["account_id", "region", "environment", "schema"])
def test_refuses_wrong_protected_target_or_shared_schema(
    release_inputs, monkeypatch, change
):
    artifact, environment_path, digest, output = release_inputs
    environment = yaml.safe_load(environment_path.read_text())
    account = environment["account_id"]
    if change == "schema":
        environment["database"]["skypilot_schema"] = environment["database"]["schema"]
    else:
        environment[change] = "wrong-target"
    environment_path.write_text(yaml.safe_dump(environment))
    monkeypatch.setattr(
        migration_preflight,
        "Installer",
        lambda *args, **kwargs: pytest.fail(
            "Protected target validation must precede AWS"
        ),
    )
    with pytest.raises(Refusal, match="target|separate schemas"):
        migration_preflight.prepare(
            artifact,
            environment_path,
            SOURCE,
            digest,
            ["api"],
            output,
            account=account,
            region="us-east-1",
        )
