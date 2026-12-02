"""Compose selected SkyPilot upgrades through the fenced installer transport."""

import contextlib
import copy
import json
from types import SimpleNamespace

import pytest
import yaml

from installation import automatic_release
from installation.automatic_migration import migrate_under_claim
from installation.config import Refusal, validate
from installation.image_provenance import SKYPILOT_BUILD_CONTRACT
from installation.release_fence import ReleaseFence
from . import test_release_fence, test_scoped_release
from .test_automatic_release import BACKUP, SHA256


@pytest.fixture
def upgrade(tmp_path, environment, release, monkeypatch):
    environment["skypilot_request_state"] = {
        "claim": "retained-requests",
        "uid": "12345678-1234-1234-1234-1234567890ab",
    }
    release["image_sources"]["skypilot-api"]["build_contract"] = SKYPILOT_BUILD_CONTRACT
    release["images"]["skypilot-api"] = "sha256:" + "b" * 64
    installer, cluster, tools, calls = test_scoped_release.verified_scoped.__wrapped__(
        tmp_path, environment, release, monkeypatch
    )
    validate(installer.env, release, control_plane_only=True)
    store = test_release_fence.Store()
    store.attach(installer)
    for doc in installer.docs:
        if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "skypilot-config":
            current = copy.deepcopy(doc)
            current["metadata"].update(uid="fixture-bootstrap", resourceVersion="1")
            cluster.objects[(doc["kind"], doc["metadata"]["name"])] = current
    original = installer.kube
    settings = {
        "version": "0.14.3",
        "uid": environment["skypilot_request_state"]["uid"],
        "interrupt": False,
    }

    def kube(*args, **kwargs):
        if args[:2] == ("get", "persistentvolumeclaim"):
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "metadata": {
                            "name": "retained-requests",
                            "namespace": environment["skypilot_namespace"],
                            "uid": settings["uid"],
                        },
                        "spec": {
                            "volumeName": "retained-volume",
                            "accessModes": ["ReadWriteOnce"],
                        },
                        "status": {"phase": "Bound"},
                    }
                )
            )
        if args[:2] == ("get", "deployment"):
            return cluster.kube("get", "Deployment", *args[2:], **kwargs)
        if (
            args[:2] == ("exec", "deployment/skypilot-api")
            and "print(version('skypilot'))" in args[-1]
        ):
            return SimpleNamespace(stdout=settings["version"])
        result = original(*args, **kwargs)
        if (
            settings["interrupt"]
            and args[0] == "apply"
            and "skypilot-api" in kwargs.get("data", "")
            and "kind: Deployment" in kwargs["data"]
        ):
            settings["interrupt"] = False
            raise SystemExit("lost rollout acknowledgement")
        return result

    installer.kube = kube
    installer.backup_evidence = lambda: installer.receipt.update(
        backup_evidence={"identifier": "fixture-restorable-snapshot"}
    )
    installer.receipt.pop("migration")
    installer.receipt["schema_readback"] = {
        "revision": release["schema"]["observed"]["head"],
        "schema": environment["database"]["schema"],
        "database": environment["database"]["database"],
    }
    installer.begin_promotion(["domain", "skypilot"])
    return installer, cluster, store, settings


@pytest.mark.parametrize("interrupted", [False, True])
def test_supported_upgrade_and_interrupted_readback_keep_state_without_reapply(
    upgrade, interrupted
):
    installer, cluster, store, settings = upgrade
    selected = ["domain", "skypilot"]
    migrate_under_claim(installer, selected)
    assert (
        installer.receipt["skypilot_migration"]["state"]["retention"]
        == "external-owner"
    )
    settings["interrupt"] = interrupted
    if interrupted:
        with pytest.raises(SystemExit, match="acknowledgement"):
            installer.scoped_release(["skypilot"], "verified-user")
        writes = [call for call in cluster.calls if call[0] in {"create", "apply"}]
        migrate_under_claim(installer, selected)
        assert installer.receipt["stage"] == "rollout"
    installer.scoped_release(["skypilot"], "verified-user")
    if interrupted:
        assert [
            call for call in cluster.calls if call[0] in {"create", "apply"}
        ] == writes
    with pytest.raises(Refusal, match="target/runtime readiness"):
        ReleaseFence(installer).finalize(selected)
    assert store.read(ReleaseFence(installer).key)[0]["status"] == "domain-checked"
    assert all(
        item["kind"] != "PersistentVolumeClaim" for item in installer.receipt["objects"]
    )


@pytest.mark.parametrize("invalid", ["old", "replaced"])
def test_unsupported_or_replaced_state_refuses_before_mutation(upgrade, invalid):
    installer, cluster, _, settings = upgrade
    settings["version" if invalid == "old" else "uid"] = (
        "0.12.0" if invalid == "old" else "wrong-uid"
    )
    with pytest.raises(Refusal):
        migrate_under_claim(installer, ["domain", "skypilot"])
    assert not [
        call for call in cluster.calls if call[0] in {"apply", "create", "delete"}
    ]


def test_automatic_coordinator_retains_skypilot_release_pending_target_readiness(
    upgrade, tmp_path, monkeypatch
):
    installer, cluster, store, _ = upgrade
    source = installer.lock["source_revision"]
    directory = tmp_path / "release-inputs"
    directory.mkdir()
    delivery = {"source_revision": source}
    (directory / "delivery-receipt.json").write_text(json.dumps(delivery))
    environment_path = tmp_path / "environment.yaml"
    environment_path.write_text(yaml.safe_dump(installer.env))
    preflight = tmp_path / "preflight.json"
    preflight.write_text(
        json.dumps(
            {
                "source_revision": source,
                "lock_sha256": SHA256,
                "applicable": ["skypilot"],
                "backup_evidence": BACKUP,
            }
        )
    )
    installer.receipt_path.unlink()
    installer.preflight = lambda: None
    installer.exclusive = lambda: contextlib.nullcontext()
    monkeypatch.setattr(
        automatic_release,
        "prepare",
        lambda *args, **kwargs: {"backup_evidence": BACKUP},
    )
    monkeypatch.setattr(automatic_release, "verify_files", lambda *args: installer.lock)
    monkeypatch.setattr(automatic_release, "Installer", lambda *args: installer)
    with pytest.raises(Refusal, match="target/runtime readiness"):
        automatic_release.promote(
            directory,
            environment_path,
            source,
            SHA256,
            ["domain", "skypilot"],
            preflight,
            installer.directory,
            "verified-user",
            account=installer.env["account_id"],
            region=installer.env["region"],
        )
    current, _ = store.read(ReleaseFence(installer).key)
    assert current["status"] == "domain-checked"
    assert store.read(installer.lock_key)[0]["run_id"] == installer.run_id
    assert current["completed"] == [
        "skypilot-migration",
        "rollout",
        "private-verification",
        "verification",
    ]
    assert set(current["rollout_images"]) == {"superplane-api", "skypilot-api"}
    retained, _ = store.read(installer.recovery_journal.key)
    assert retained["release_lock"] == installer.lock
    assert retained["delivery_receipt"] == delivery
    assert retained["status"] != "installed-and-verified"
    assert cluster.objects[("Deployment", "skypilot-api")]["spec"]["replicas"] == 1
