"""Check retained backup evidence at the migration mutation boundary."""

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from installation.config import Refusal
from installation.runner import Installer
import installation.runner as runner


NOW = datetime(2026, 11, 21, 12, tzinfo=UTC)


@pytest.fixture
def backup_transport(tmp_path, environment, release, monkeypatch):
    installer = Installer(environment, release, tmp_path)
    instance = {
        "DBInstanceIdentifier": environment["database"]["identifier"],
        "DBInstanceStatus": "available",
        "DbiResourceId": "db-fixture",
    }
    snapshot = {
        "DBSnapshotIdentifier": environment["database"]["backup_id"],
        "DBInstanceIdentifier": instance["DBInstanceIdentifier"],
        "DbiResourceId": instance["DbiResourceId"],
        "Status": "available",
        "SnapshotCreateTime": (NOW - timedelta(minutes=15)).isoformat(),
    }
    calls = []

    def aws(*args):
        calls.append(args)
        if "describe-db-instances" in args:
            response = {"DBInstances": [copy.deepcopy(instance)]}
        else:
            assert "describe-db-snapshots" in args
            assert args[-1] == environment["database"]["backup_id"]
            response = {"DBSnapshots": [copy.deepcopy(snapshot)]}
        return SimpleNamespace(stdout=json.dumps(response))

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(installer, "aws", aws)
    monkeypatch.setattr(runner, "datetime", FixedDateTime)
    return installer, instance, snapshot, calls


def test_current_backup_is_observed_and_persisted_before_migration(
    backup_transport, monkeypatch
):
    installer, instance, snapshot, calls = backup_transport
    effects = []
    installer.receipt["remote_lock"] = {"etag": "retained"}
    monkeypatch.setattr(installer, "existing", lambda job: None)
    monkeypatch.setattr(installer, "apply", lambda jobs: effects.append("apply"))
    monkeypatch.setattr(installer, "wait_job", lambda job: effects.append("wait"))
    installer.migrate()
    assert effects == ["apply", "wait"]
    assert [args[1] for args in calls] == [
        "describe-db-instances",
        "describe-db-snapshots",
    ]
    evidence = installer.receipt["backup_evidence"]
    assert evidence["identifier"] == snapshot["DBSnapshotIdentifier"]
    assert evidence["source_resource_id"] == instance["DbiResourceId"]
    assert evidence["verified_at"] == NOW.isoformat()
    assert json.loads(installer.receipt_path.read_text())["backup_evidence"] == evidence
    assert installer.receipt["migration"]["job"]
    snapshot["Status"] = "creating"
    with pytest.raises(Refusal, match="Restorable backup"):
        installer.migrate()
    assert effects == ["apply", "wait"]


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("Status", "creating", "Restorable backup does not match"),
        (
            "DBInstanceIdentifier",
            "another-database",
            "Restorable backup does not match",
        ),
        ("DbiResourceId", "another-resource", "Restorable backup does not match"),
        (
            "DBSnapshotIdentifier",
            "another-snapshot",
            "Restorable backup does not match",
        ),
        ("SnapshotCreateTime", None, "no valid creation time"),
        ("SnapshotCreateTime", (NOW - timedelta(days=2)).isoformat(), "stale"),
        ("SnapshotCreateTime", (NOW + timedelta(minutes=2)).isoformat(), "future"),
    ],
)
def test_invalid_snapshot_stops_before_migration(
    backup_transport, monkeypatch, field, value, error
):
    installer, _, snapshot, _ = backup_transport
    installer.receipt["remote_lock"] = {"etag": "retained"}
    snapshot[field] = value
    monkeypatch.setattr(installer, "existing", lambda job: pytest.fail("job was read"))
    with pytest.raises(Refusal, match=error):
        installer.migrate()
    assert "migration" not in installer.receipt


def test_migration_requires_persisted_lock_and_stable_snapshot(
    backup_transport, monkeypatch
):
    installer, _, snapshot, calls = backup_transport
    monkeypatch.setattr(installer, "existing", lambda job: pytest.fail("job was read"))
    with pytest.raises(Refusal, match="exclusive installation lock"):
        installer.migrate()
    assert calls == []
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.backup_evidence()
    snapshot["SnapshotCreateTime"] = (NOW - timedelta(minutes=10)).isoformat()
    with pytest.raises(Refusal, match="changed since the release"):
        installer.migrate()
    assert "migration" not in installer.receipt


def test_failed_migration_retry_observes_existing_job_without_reapplying(
    backup_transport, monkeypatch
):
    installer, _, _, calls = backup_transport
    installer.receipt["remote_lock"] = {"etag": "retained"}
    jobs = []
    monkeypatch.setattr(installer, "existing", lambda job: jobs[0] if jobs else None)
    monkeypatch.setattr(installer, "apply", lambda documents: jobs.extend(documents))

    def fail_job(job):
        assert job["metadata"]["name"] == jobs[0]["metadata"]["name"]
        raise Refusal(
            "Installation Job failed; inspect its terminal state before resuming"
        )

    monkeypatch.setattr(installer, "wait_job", fail_job)
    for _ in range(2):
        with pytest.raises(Refusal, match="Installation Job failed"):
            installer.migrate()
    assert len(jobs) == 1
    assert [args[1] for args in calls] == [
        "describe-db-instances",
        "describe-db-snapshots",
        "describe-db-instances",
        "describe-db-snapshots",
    ]
    assert "migration" not in installer.receipt
    assert installer.receipt["backup_evidence"]["identifier"]


def test_missing_backup_or_replaced_instance_stops_before_job(
    backup_transport, monkeypatch
):
    installer, instance, _, calls = backup_transport
    installer.receipt["remote_lock"] = {"etag": "retained"}
    monkeypatch.setattr(installer, "existing", lambda job: pytest.fail("job was read"))
    installer.env["database"]["backup_id"] = ""
    with pytest.raises(Refusal, match="selected database backup is required"):
        installer.migrate()
    assert calls == []
    installer.env["database"]["backup_id"] = "superplane-backup"
    instance["DbiResourceId"] = ""
    with pytest.raises(Refusal, match="unavailable or was replaced"):
        installer.migrate()
    assert [args[1] for args in calls] == ["describe-db-instances"]
    assert "migration" not in installer.receipt
