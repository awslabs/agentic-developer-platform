"""Check the guarded API migration stage without enabling automatic mutation."""

import copy

import pytest

from installation.automatic_migration import migrate_under_claim
from installation.config import Refusal
from installation.release_fence import ReleaseFence
from . import test_release_fence


@pytest.fixture
def promotion(tmp_path, environment, release):
    return test_release_fence.promotion.__wrapped__(tmp_path, environment, release)


def test_migration_receipt_is_recorded_only_under_retained_claim(
    promotion, monkeypatch
):
    installer, store, _ = promotion
    installer.begin_promotion(["api"])
    effects = []
    monkeypatch.setattr(
        installer, "verify_deployment_identity", lambda: effects.append("role")
    )

    def migrate():
        effects.append("migration")
        installer.receipt["backup_evidence"] = {"identifier": "verified-snapshot"}
        installer.receipt["migration"] = {
            "schema": installer.lock["schema"]["observed"]["head"]
        }

    monkeypatch.setattr(installer, "migrate", migrate)
    migrate_under_claim(installer, ["api"])
    current, _ = store.read(ReleaseFence(installer).key)
    assert effects == ["role", "migration"]
    assert current["status"] == "partial"
    assert current["completed"] == ["migration"]
    assert current["backup_evidence"]["identifier"] == "verified-snapshot"
    monkeypatch.setattr(
        installer, "backup_evidence", lambda: effects.append("backup-readback")
    )
    migrate_under_claim(installer, ["api"])
    assert effects == ["role", "migration", "backup-readback"]
    assert store.read(ReleaseFence(installer).key)[0]["completed"] == ["migration"]


def test_missing_promotion_refuses_before_migration(promotion, monkeypatch):
    installer, store, _ = promotion
    monkeypatch.setattr(
        installer, "migrate", lambda: pytest.fail("Migration ran without promotion")
    )
    with pytest.raises(Refusal, match="retained promotion"):
        migrate_under_claim(installer, ["api"])
    assert store.writes == []


def test_sky_upgrade_refuses_before_api_migration_or_replay(promotion, monkeypatch):
    installer, store, _ = promotion
    installer.begin_promotion(["api", "migrations"])
    monkeypatch.setattr(
        installer,
        "migrate",
        lambda: pytest.fail("API migration ran before SkyPilot gate"),
    )
    with pytest.raises(Refusal, match="SkyPilot upgrade requires"):
        migrate_under_claim(installer, ["api", "migrations"])
    assert len(store.writes) == 1
    assert "migration" not in installer.receipt["completed"]


def test_stale_promotion_refuses_before_backup_or_migration(promotion, monkeypatch):
    installer, store, _ = promotion
    installer.begin_promotion(["api"])
    key = ReleaseFence(installer).key
    value, etag = store.objects[key]
    changed = copy.deepcopy(value)
    changed["source_revision"] = "b" * 40
    store.objects[key] = changed, etag
    monkeypatch.setattr(
        installer, "migrate", lambda: pytest.fail("Stale claim mutated DB")
    )
    with pytest.raises(Refusal, match="Protected promotion changed"):
        migrate_under_claim(installer, ["api"])


def test_failed_backup_records_failure_without_migration(promotion, monkeypatch):
    installer, store, _ = promotion
    installer.begin_promotion(["api"])
    monkeypatch.setattr(installer, "verify_deployment_identity", lambda: None)

    def missing_backup():
        raise Refusal("A selected database backup is required")

    monkeypatch.setattr(installer, "migrate", missing_backup)
    with pytest.raises(Refusal, match="backup"):
        migrate_under_claim(installer, ["api"])
    current, _ = store.read(ReleaseFence(installer).key)
    assert current["status"] == "failed"
    assert "migration" not in current["completed"]
