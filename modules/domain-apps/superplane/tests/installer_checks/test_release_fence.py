"""Exercise protected promotion claims with a conditional, in-memory S3 transport."""

import copy
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx

from installation.config import Refusal, digest
from installation.release_fence import ReleaseFence
from installation.runner import Installer
from . import test_scoped_release


@pytest.fixture
def release_transport(tmp_path, environment, release, monkeypatch):
    return test_scoped_release.verified_scoped.__wrapped__(
        tmp_path, environment, release, monkeypatch
    )


class Store:
    def __init__(self):
        self.objects = {}
        self.writes = []
        self.lost_response = False
        self.versioned = True

    def read(self, key):
        entry = self.objects.get(key)
        return (copy.deepcopy(entry[0]), entry[1]) if entry else (None, None)

    def aws(self, *args, **kwargs):
        if args[:2] == ("s3api", "get-bucket-versioning"):
            return SimpleNamespace(
                stdout=json.dumps(
                    {"Status": "Enabled" if self.versioned else "Suspended"}
                )
            )
        assert args[:2] == ("s3api", "put-object")
        key = args[args.index("--key") + 1]
        expected = self.objects[key][1] if key in self.objects else None
        if "--if-none-match" in args:
            assert expected is None and args[args.index("--if-none-match") + 1] == "*"
        else:
            assert args[args.index("--if-match") + 1] == expected
        value = json.loads(Path(args[args.index("--body") + 1]).read_text())
        etag = f'"version-{len(self.writes) + 1}"'
        self.objects[key] = (value, etag)
        self.writes.append((key, copy.deepcopy(value)))
        if self.lost_response:
            self.lost_response = False
            raise Refusal("lost S3 acknowledgement")
        return SimpleNamespace(stdout=json.dumps({"ETag": etag, "VersionId": etag}))

    def attach(self, installer):
        installer.read_s3_json = self.read
        installer.aws = self.aws
        nonce = "c" * 32
        value = {
            "run_id": installer.run_id,
            "installation_id": installer.owner,
            "nonce": nonce,
        }
        self.objects[installer.lock_key] = (copy.deepcopy(value), '"installation-etag"')
        installer.receipt["lock_attempt"] = {
            "bucket": installer.bucket,
            "key": installer.lock_key,
            "value": value,
        }
        installer.receipt["remote_lock"] = {
            "bucket": installer.bucket,
            "key": installer.lock_key,
            "etag": '"installation-etag"',
        }


@pytest.fixture
def promotion(tmp_path, environment, release):
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    previous = subprocess.check_output(["git", "rev-parse", "HEAD^"], text=True).strip()
    release["source_revision"] = source
    store = Store()
    installer = Installer(environment, release, tmp_path)
    store.attach(installer)
    return installer, store, previous


@pytest.fixture
def target_checked(promotion):
    installer, store, _ = promotion
    installer.lock["images"]["superplane-paid-worker"] = "sha256:" + "a" * 64
    installer.begin_promotion(["controller", "domain"])
    installer.receipt.update(
        schema_readback={
            "revision": installer.lock["schema"]["observed"]["head"],
            "schema": installer.env["database"]["schema"],
            "database": installer.env["database"]["database"],
        },
        private_verification={
            "workspace_execution_ready": True,
            "serving_workload_ready": False,
            "runtime_eligibility": {
                "release_id": installer.release,
                "source_revision": installer.lock["source_revision"],
                "organization_id": installer.env["org_id"],
                "worker_image_digest": installer.lock["images"][
                    "superplane-paid-worker"
                ],
                "worker_state": "executable",
                "profiles_sha256": "b" * 64,
                "checks": {
                    "operation_runtime": True,
                    "producer": True,
                    "installed_worker": True,
                },
            },
        },
        verification={
            "authenticated": True,
            "workspace_execution_ready": True,
            "workspace_id": installer.env["workspace_id"],
            "release_id": installer.release,
            "target_eligibility": {
                "release_id": installer.release,
                "source_revision": installer.lock["source_revision"],
                "organization_id": installer.env["org_id"],
                "workspace_id": installer.env["workspace_id"],
                "cluster_id": installer.env["cluster_id"],
                "profiles_sha256": "b" * 64,
                "profiles": ["approved-model"],
                "non_admitting": True,
            },
        },
        completed=["rollout", "private-verification", "verification"],
    )
    ReleaseFence(installer).record()
    return installer, store


@pytest.mark.parametrize("action", ["finalize", "replay", "successor"])
@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("verification", "workspace_id", None),
        ("verification", "workspace_id", "other-workspace"),
        ("verification", "release_id", "other-release"),
        ("verification", "workspace_execution_ready", False),
        ("verification", "workspace_execution_ready", None),
        ("private_verification", "workspace_execution_ready", False),
        ("private_verification", "workspace_execution_ready", None),
    ],
)
def test_incomplete_target_cannot_finalize_replay_or_allow_successor(
    target_checked, action, section, field, value, monkeypatch
):
    installer, store = target_checked
    fence = ReleaseFence(installer)
    if value is None:
        installer.receipt[section].pop(field)
    else:
        installer.receipt[section][field] = value
    fence.record()
    current, etag = store.read(fence.key)
    if action != "finalize":
        store.objects[fence.key] = ({**current, "status": "verified"}, etag)
    writes = len(store.writes)
    with pytest.raises(Refusal, match="target/runtime readiness"):
        if action == "finalize":
            fence.finalize(["controller", "domain"])
        elif action == "replay":
            store.objects.pop(installer.lock_key)
            fence.replay_verified(["controller", "domain"], None)
        else:
            installer.lock["source_revision"] = "e" * 40
            current = store.objects[fence.key][0]
            current["run_id"] = "previous-run"
            monkeypatch.setattr(
                "installation.release_fence.subprocess.run",
                lambda *args, **kwargs: SimpleNamespace(returncode=0),
            )
            fence.claim(["controller", "domain"])
    assert len(store.writes) == writes
    assert installer.receipt["status"] != "installed-and-verified"


@pytest.mark.parametrize(
    "runtime_case",
    [
        "missing",
        "healthy",
        "prepared",
        "wrong-image",
        "wrong-source",
        "target-denied",
        "profile-mismatch",
    ],
)
def test_full_mode_release_requires_nonpaid_runtime_proof(
    tmp_path, environment, release, monkeypatch, runtime_case
):
    from .test_complete_command import setup

    installer, tools = setup(tmp_path, environment, release, monkeypatch)
    original = tools.call

    def unchecked(args, **kwargs):
        result = original(args, **kwargs)
        if args[-1] == "readiness":
            payload = json.loads(result.stdout)
            payload["observations"]["monitor"]["status"] = "not_checked"
            result.stdout = json.dumps(payload)
        return result

    monkeypatch.setattr(tools, "call", unchecked)
    installer.preflight()
    installer.route(True)
    installer.private_services()
    if runtime_case != "missing":
        installer.env["paid_worker"] = {"mode": "native-controller"}
        installer.lock["images"]["superplane-paid-worker"] = "sha256:" + "a" * 64
        profiles = environment["controller_profiles"]["tenants"][environment["org_id"]][
            "workspaces"
        ][environment["workspace_id"]]
        requests = []
        original_http = tools.http

        def runtime(args, **kwargs):
            if "--org-id" not in args:
                return unchecked(args, **kwargs)
            requests.append(args)
            assert args[-1] == installer.env["org_id"]
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "release_id": installer.release,
                        "source_revision": "f" * 40
                        if runtime_case == "wrong-source"
                        else installer.lock["source_revision"],
                        "domain_auth_enforced": True,
                        "runtime_eligibility": {
                            "organization_id": environment["org_id"],
                            "worker_image_digest": "sha256:"
                            + ("f" if runtime_case == "wrong-image" else "a") * 64,
                            "worker_state": "prepared"
                            if runtime_case == "prepared"
                            else "executable",
                            "checks": {
                                "operation_runtime": True,
                                "producer": True,
                                "installed_worker": True,
                            },
                        },
                    }
                )
            )

        def catalog(url, headers=None, **kwargs):
            if not url.endswith("/deployment-profiles"):
                return original_http(url, headers=headers, **kwargs)
            requests.append(("GET", url))
            assert headers == {"Authorization": "Bearer verified-user"}
            return httpx.Response(
                200,
                headers={"X-Superplane-Release": installer.release},
                json={
                    "workspace_id": environment["workspace_id"],
                    "can_submit": runtime_case != "target-denied",
                    "profiles": [
                        {
                            "profile_id": name,
                            "image": value["workload"]["image"]
                            if runtime_case != "profile-mismatch"
                            else "other-image",
                        }
                        for name, value in profiles.items()
                    ],
                },
            )

        monkeypatch.setattr(tools, "call", runtime)
        monkeypatch.setattr("installation.runner.httpx.get", catalog)
    if runtime_case in {"target-denied", "profile-mismatch"}:
        with pytest.raises(Refusal, match="runtime"):
            installer.verify("verified-user")
    else:
        installer.verify("verified-user")
    assert installer.control_plane_only is False
    assert installer.receipt["verification"]["authenticated"] is True
    assert installer.receipt["verification"]["workspace_execution_ready"] is (
        runtime_case == "healthy"
    )
    private = installer.receipt["private_verification"]
    assert private["workspace_execution_ready"] is (runtime_case == "healthy")
    assert (
        private["authenticated_observation_delivery"]["monitor"]["status"]
        == "not_checked"
    )
    store = Store()
    store.attach(installer)
    selected = ["controller", "domain"]
    installer.begin_promotion(selected)
    installer.receipt["completed"] = ["rollout", "private-verification", "verification"]
    fence = ReleaseFence(installer)
    fence.record()
    if runtime_case == "healthy":
        fence.finalize(selected)
        assert store.read(fence.key)[0]["status"] == "verified"
        assert (
            installer.receipt["verification"]["target_eligibility"]["non_admitting"]
            is True
        )
        assert len(requests) == 2
    else:
        with pytest.raises(Refusal, match="target/runtime readiness"):
            fence.finalize(selected)
        assert store.read(fence.key)[0]["status"] == "domain-checked"
    assert store.read(installer.lock_key)[0]["run_id"] == installer.run_id


@pytest.mark.parametrize("action", ["finalize", "replay", "successor"])
@pytest.mark.parametrize(
    "section,field,value",
    [
        ("runtime_eligibility", "release_id", "other-release"),
        ("runtime_eligibility", "source_revision", "f" * 40),
        ("runtime_eligibility", "organization_id", "other-organization"),
        ("runtime_eligibility", "worker_image_digest", "sha256:" + "f" * 64),
        ("runtime_eligibility", "checks", {"installed_worker": True}),
        ("runtime_eligibility", "worker_state", "prepared"),
        ("target_eligibility", "workspace_id", "other-workspace"),
        ("target_eligibility", "cluster_id", "other-cluster"),
        ("target_eligibility", "profiles_sha256", "f" * 64),
        ("target_eligibility", "profiles", []),
        ("target_eligibility", "non_admitting", False),
    ],
)
def test_runtime_evidence_must_match_protected_release(
    target_checked, monkeypatch, action, section, field, value
):
    installer, store = target_checked
    outer = (
        "private_verification" if section == "runtime_eligibility" else "verification"
    )
    installer.receipt[outer][section][field] = value
    fence = ReleaseFence(installer)
    fence.record()
    current, etag = store.read(fence.key)
    if action != "finalize":
        store.objects[fence.key] = ({**current, "status": "verified"}, etag)
    writes = len(store.writes)
    with pytest.raises(Refusal, match="target/runtime readiness"):
        if action == "finalize":
            fence.finalize(["controller", "domain"])
        elif action == "replay":
            store.objects.pop(installer.lock_key)
            fence.replay_verified(["controller", "domain"], None)
        else:
            installer.run_id = "successor"
            store.attach(installer)
            installer.lock["source_revision"] = "f" * 40
            monkeypatch.setattr(
                subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
            )
            fence.claim(["controller", "domain"])
    assert len(store.writes) == writes


def test_claim_records_verified_stage_receipts_and_replays_same_attempt(promotion):
    installer, store, _ = promotion
    claim = installer.begin_promotion(["domain"])
    assert claim["source_revision"] == installer.lock["source_revision"]
    assert claim["images"] == installer.lock["images"]
    assert installer.begin_promotion(["domain"]) == claim
    assert len(store.writes) == 1

    installer.receipt["backup_evidence"] = {"identifier": "snapshot-fixture"}
    installer.receipt["migration"] = {
        "schema": installer.lock["schema"]["observed"]["head"]
    }
    installer.receipt["completed"].append("migration")
    ReleaseFence(installer).record()
    current, _ = store.read(ReleaseFence(installer).key)
    assert current["status"] == "partial"
    assert current["completed"] == ["migration"]
    assert current["backup_evidence"] == installer.receipt["backup_evidence"]
    assert current["migration"] == installer.receipt["migration"]

    installer.receipt["status"] = "failed"
    installer.receipt["rollout_images"] = {
        "superplane-api": {"api": "image@sha256:" + "b" * 64}
    }
    ReleaseFence(installer).record()
    current, _ = store.read(ReleaseFence(installer).key)
    assert current["status"] == "failed"
    assert current["rollout_images"] == installer.receipt["rollout_images"]
    assert installer.begin_promotion(["domain"]) == current
    assert len(store.writes) == 3


def test_finalization_requires_checks_and_reconciles_lost_acknowledgement(
    target_checked,
):
    installer, store = target_checked
    selected = ["controller", "domain"]
    fence = ReleaseFence(installer)
    installer.begin_promotion(selected)
    installer.receipt["delivery_receipt"] = {
        "source_revision": installer.lock["source_revision"]
    }
    installer.receipt["schema_readback"] = {
        "revision": installer.lock["schema"]["observed"]["head"],
        "schema": installer.env["database"]["schema"],
        "database": installer.env["database"]["database"],
    }
    installer.receipt["verification"]["authenticated"] = False
    installer.receipt["completed"] = [
        "rollout",
        "private-verification",
        "verification",
    ]
    fence.record()
    with pytest.raises(Refusal, match="authenticated checks"):
        fence.finalize(selected)
    assert store.read(fence.key)[0]["status"] == "domain-checked"

    installer.receipt["verification"]["authenticated"] = True
    fence.record()
    store.lost_response = True
    fence.finalize(selected)
    assert store.read(fence.key)[0]["status"] == "verified"
    assert installer.receipt["status"] == "installed-and-verified"
    assert "promotion_attempt" not in installer.receipt
    assert len(store.writes) == 5


def test_verified_target_replay_is_read_only(target_checked):
    installer, store = target_checked
    fence = ReleaseFence(installer)
    fence.finalize(["controller", "domain"])
    current, _ = store.read(fence.key)
    store.objects.pop(installer.lock_key)
    writes = len(store.writes)
    assert fence.replay_verified(["controller", "domain"], None) == current
    assert len(store.writes) == writes


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("retained-lock", "retains an installation lock"),
        ("different-selection", "No matching finalized release"),
        ("partial", "No matching finalized release"),
        ("malformed-verification", "No matching finalized release"),
        ("changed-after-read", "Protected promotion changed during replay"),
    ],
)
def test_verified_target_replay_preserves_existing_guards(
    target_checked, failure, message
):
    installer, store = target_checked
    fence = ReleaseFence(installer)
    selected = ["controller", "domain"]
    fence.finalize(selected)
    current, etag = store.read(fence.key)
    if failure != "retained-lock":
        store.objects.pop(installer.lock_key)
    if failure == "different-selection":
        selected = ["monitor", "domain"]
    elif failure == "partial":
        store.objects[fence.key] = ({**current, "status": "domain-checked"}, etag)
    elif failure == "malformed-verification":
        store.objects[fence.key] = ({**current, "verification": None}, etag)
    elif failure == "changed-after-read":

        def concurrent_claim(key):
            if key == installer.lock_key:
                store.objects[fence.key] = (current, '"replaced"')
            return store.read(key)

        installer.read_s3_json = concurrent_claim
    writes = len(store.writes)
    with pytest.raises(Refusal, match=message):
        fence.replay_verified(selected, None)
    assert len(store.writes) == writes


def test_stale_run_and_duplicate_new_run_cannot_reclaim_promotion(
    promotion, tmp_path, environment, release
):
    installer, store, older_source = promotion
    installer.begin_promotion(["domain"])

    older_lock = copy.deepcopy(release)
    older_lock["source_revision"] = older_source
    older = Installer(environment, older_lock, tmp_path / "older")
    (tmp_path / "older").mkdir()
    store.attach(older)
    with pytest.raises(Refusal, match="requires recovery"):
        older.begin_promotion(["domain"])
    current, _ = store.read(ReleaseFence(installer).key)
    store.objects[ReleaseFence(installer).key] = (
        {**current, "status": "verified"},
        '"checked"',
    )
    with pytest.raises(Refusal, match="Older or unrelated"):
        older.begin_promotion(["domain"])
    duplicate = Installer(environment, release, tmp_path / "duplicate")
    (tmp_path / "duplicate").mkdir()
    store.attach(duplicate)
    with pytest.raises(Refusal, match="original receipt"):
        duplicate.begin_promotion(["domain"])
    assert len(store.writes) == 1


def test_lost_acknowledgement_reconciles_original_claim(promotion):
    installer, store, _ = promotion
    store.lost_response = True
    claim = installer.begin_promotion(["domain"])
    assert claim == store.read(ReleaseFence(installer).key)[0]
    assert "promotion_attempt" not in installer.receipt
    assert len(store.writes) == 1
    store.objects[ReleaseFence(installer).key] = (
        {**claim, "release_id": "f" * 64},
        '"other"',
    )
    with pytest.raises(Refusal, match="Protected promotion changed"):
        ReleaseFence(installer).guard()


def test_claim_requires_matching_exclusive_lock(promotion):
    installer, store, _ = promotion
    store.objects[installer.lock_key][0]["nonce"] = "d" * 32
    with pytest.raises(Refusal, match="Promotion lock differs"):
        installer.begin_promotion(["domain"])
    assert not store.writes


def test_claim_refuses_unversioned_protected_bucket(promotion):
    installer, store, _ = promotion
    store.versioned = False
    with pytest.raises(Refusal, match="version history"):
        installer.begin_promotion(["domain"])
    assert not store.writes


def test_scoped_release_persists_checked_rollout_and_auth_receipts(release_transport):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])

    installer.scoped_release(["domain"], "verified-user")

    value, _ = store.read(ReleaseFence(installer).key)
    assert value["status"] == "domain-checked"
    assert value["completed"] == ["rollout", "private-verification", "verification"]
    assert value["rollout_images"] == installer.receipt["rollout_images"]
    assert value["private_verification"] == installer.receipt["private_verification"]
    assert value["verification"] == installer.receipt["verification"]
    assert all(args[0] in {"get", "apply", "rollout"} for args in cluster.calls)


def test_changed_fence_stops_scoped_release_before_kubernetes_mutation(
    release_transport,
):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])
    key = ReleaseFence(installer).key
    value, _ = store.read(key)
    store.objects[key] = ({**value, "release_id": "f" * 64}, '"other"')

    with pytest.raises(Refusal, match="Protected promotion changed"):
        installer.scoped_release(["domain"], "verified-user")

    assert installer.receipt["status"] == "failed"
    assert not cluster.calls
    assert not calls


def test_failed_private_check_is_durable_and_cannot_claim_success(release_transport):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])
    tools.failure = "private-health"

    with pytest.raises(Refusal, match="identity policy"):
        installer.scoped_release(["domain"], "verified-user")

    value, _ = store.read(ReleaseFence(installer).key)
    assert value["status"] == "failed"
    assert value["completed"] == ["rollout"]
    assert value["rollout_images"] == installer.receipt["rollout_images"]
    assert "verification" not in value
    assert not [call for call in calls if call[0] == "http"]


def test_migration_rechecks_promotion_before_job_apply(promotion, monkeypatch):
    installer, store, _ = promotion
    installer.begin_promotion(["domain"])
    monkeypatch.setattr(installer, "backup_evidence", lambda: None)
    monkeypatch.setattr(installer, "existing", lambda job: None)
    effects = []
    monkeypatch.setattr(installer, "apply", lambda docs: effects.append(docs))
    key = ReleaseFence(installer).key
    value, _ = store.read(key)
    store.objects[key] = ({**value, "run_id": "replaced"}, '"other"')

    with pytest.raises(Refusal, match="Protected promotion changed"):
        installer.migrate()
    assert effects == []


def test_queued_stale_source_cannot_overwrite_newer_claim(
    promotion, tmp_path, environment, release
):
    newer, store, previous = promotion
    previous_lock = copy.deepcopy(release)
    previous_lock["source_revision"] = previous
    older_dir = tmp_path / "older"
    older_dir.mkdir()
    older = Installer(environment, previous_lock, older_dir)
    store.attach(older)
    store.attach(newer)
    joined = threading.Barrier(2)
    committed = threading.Event()
    attempted = threading.Event()

    def promote_newer():
        joined.wait(timeout=5)
        claim = newer.begin_promotion(["domain"])
        committed.set()
        assert attempted.wait(timeout=5)
        return claim

    def promote_older():
        joined.wait(timeout=5)
        assert committed.wait(timeout=5)
        with pytest.raises(Refusal, match="Promotion lock differs"):
            older.begin_promotion(["domain"])
        attempted.set()
        store.attach(older)
        with pytest.raises(Refusal, match="requires recovery"):
            older.begin_promotion(["domain"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        new = pool.submit(promote_newer)
        old = pool.submit(promote_older)
        claim = new.result(timeout=10)
        old.result(timeout=10)

    assert len(store.writes) == 1
    assert store.read(ReleaseFence(newer).key)[0] == claim
    assert claim["source_revision"] == release["source_revision"]
    assert not older.receipt.get("promotion")
    assert not older.receipt.get("migration")


def test_reopened_original_receipt_reconciles_claim_without_second_write(
    promotion, tmp_path, environment, release
):
    original, store, _ = promotion
    claim = original.begin_promotion(["domain"])
    original.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    original.receipt["completed"].append("migration")
    ReleaseFence(original).record()
    original.save()
    writes = len(store.writes)

    reopened_dir = tmp_path / "reopened"
    reopened_dir.mkdir()
    reopened = Installer(environment, release, reopened_dir)
    reopened.run_id = original.run_id
    reopened.receipt = json.loads(original.receipt_path.read_text())
    reopened.read_s3_json = store.read
    reopened.aws = store.aws

    current = reopened.begin_promotion(["domain"])
    assert current["release_id"] == claim["release_id"]
    assert current["completed"] == ["migration"]
    assert current["migration"] == original.receipt["migration"]
    assert reopened.receipt["promotion"]["value"] == current
    assert len(store.writes) == writes


def test_interrupted_claim_replays_only_original_attempt(
    promotion, tmp_path, environment, release, monkeypatch
):
    original, store, _ = promotion
    write = store.aws

    def interrupted(*args, **kwargs):
        if args[:2] == ("s3api", "put-object"):
            raise Refusal("lost request before conditional write")
        return write(*args, **kwargs)

    monkeypatch.setattr(original, "aws", interrupted)
    with pytest.raises(Refusal, match="outcome unknown"):
        original.begin_promotion(["domain"])
    assert (
        original.receipt["promotion_attempt"]["value"]["source_revision"]
        == release["source_revision"]
    )
    assert not store.writes

    reopened_dir = tmp_path / "reopened"
    reopened_dir.mkdir()
    reopened = Installer(environment, release, reopened_dir)
    reopened.run_id = original.run_id
    reopened.receipt = json.loads(original.receipt_path.read_text())
    reopened.read_s3_json = store.read
    reopened.aws = write
    claim = reopened.begin_promotion(["domain"])
    assert claim == store.read(ReleaseFence(reopened).key)[0]
    assert "promotion_attempt" not in reopened.receipt
    assert len(store.writes) == 1


def test_failed_health_resumes_original_release_without_reapplying_rollout(
    release_transport, tmp_path
):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])
    tools.failure = "private-health"

    with pytest.raises(Refusal, match="identity policy"):
        installer.scoped_release(["domain"], "verified-user")
    applied = [call for call in cluster.calls if call[0] == "apply"]
    assert installer.receipt["completed"] == ["rollout"]
    assert store.read(ReleaseFence(installer).key)[0]["status"] == "failed"

    reopened_dir = tmp_path / "reopened"
    reopened_dir.mkdir()
    reopened = Installer(installer.env, installer.lock, reopened_dir, tools)
    reopened.resume(json.loads(installer.receipt_path.read_text()))
    reopened.kube = installer.kube
    reopened.verify_deployment_identity = lambda: None
    reopened.read_s3_json = store.read
    reopened.aws = store.aws
    tools.installer = reopened
    tools.failure = None
    reopened.scoped_release(["domain"], "verified-user")

    assert [call for call in cluster.calls if call[0] == "apply"] == applied
    assert reopened.receipt["completed"] == [
        "rollout",
        "private-verification",
        "verification",
    ]
    current, _ = store.read(ReleaseFence(reopened).key)
    assert current["status"] == "domain-checked"
    assert current["rollout_images"] == reopened.receipt["rollout_images"]
    assert not [call for call in cluster.calls if call[0] in {"create", "delete"}]


def test_retry_refuses_drifted_image_without_reapplying_or_claiming_success(
    release_transport,
):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])
    tools.failure = "private-health"
    with pytest.raises(Refusal, match="identity policy"):
        installer.scoped_release(["domain"], "verified-user")
    applied = [call for call in cluster.calls if call[0] == "apply"]
    cluster.objects[("Deployment", "skypilot-api")]["spec"]["template"]["spec"][
        "containers"
    ][0]["image"] = "wrong@sha256:" + "a" * 64
    tools.failure = None

    with pytest.raises(Refusal, match="Rollout does not match"):
        installer.scoped_release(["domain"], "verified-user")

    assert [call for call in cluster.calls if call[0] == "apply"] == applied
    assert installer.receipt["completed"] == ["rollout"]
    assert store.read(ReleaseFence(installer).key)[0]["status"] == "failed"
    assert not [call for call in calls if call[0] == "http"]


def test_promoted_image_rollback_refuses_schema_downgrade_before_any_effect(
    release_transport,
):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])
    previous = copy.deepcopy(installer.receipt)
    previous["status"] = "installed-and-verified"
    previous["release_lock"]["schema"]["observed"]["head"] = "older-schema"
    previous["release_id"] = digest(previous["release_lock"])

    with pytest.raises(Refusal, match="Image rollback cannot reverse a schema change"):
        installer.rollback(previous, "verified-user")

    assert cluster.calls == []
    assert calls == []
    assert len(store.writes) == 1
    assert store.read(ReleaseFence(installer).key)[0]["status"] == "claimed"


@pytest.fixture
def interrupted_release(release_transport, tmp_path):
    installer, cluster, tools, calls = release_transport
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["domain"])

    def reopen():
        reopened_dir = tmp_path / "reopened"
        reopened_dir.mkdir()
        resumed = Installer(installer.env, installer.lock, reopened_dir, tools)
        resumed.resume(json.loads(installer.receipt_path.read_text()))
        resumed.kube = installer.kube
        resumed.verify_deployment_identity = lambda: None
        resumed.read_s3_json = store.read
        resumed.aws = store.aws
        tools.installer = resumed
        return resumed

    return installer, cluster, tools, calls, store, reopen


def test_post_apply_interruption_reconciles_once_and_fences_stale_race(
    interrupted_release, tmp_path, monkeypatch
):
    installer, cluster, tools, calls, store, reopen = interrupted_release
    migration = copy.deepcopy(installer.receipt["migration"])
    original_rollout = installer.rollout

    def lose_completion(selected):
        original_rollout(selected)
        raise Refusal("lost completion acknowledgement")

    monkeypatch.setattr(installer, "rollout", lose_completion)
    with pytest.raises(Refusal, match="lost completion acknowledgement"):
        installer.scoped_release(["domain"], "verified-user")
    applied = [call for call in cluster.calls if call[0] == "apply"]
    assert installer.receipt["status"] == "failed"
    assert installer.receipt["stage"] == "rollout"
    assert installer.receipt["completed"] == []
    assert store.read(ReleaseFence(installer).key)[0]["status"] == "failed"
    resumed = reopen()
    older_lock = copy.deepcopy(installer.lock)
    older_lock["source_revision"] = subprocess.check_output(
        ["git", "rev-parse", "HEAD^"], text=True
    ).strip()
    older_dir = tmp_path / "older"
    older_dir.mkdir()
    older = Installer(installer.env, older_lock, older_dir)
    barrier = threading.Barrier(2)
    finished = threading.Event()

    def recover():
        barrier.wait(timeout=5)
        resumed.scoped_release(["domain"], "verified-user")
        finished.set()

    def attempt_stale():
        barrier.wait(timeout=5)
        assert finished.wait(timeout=10)
        store.attach(older)
        with pytest.raises(Refusal, match="requires recovery"):
            older.begin_promotion(["domain"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        recovery = pool.submit(recover)
        stale = pool.submit(attempt_stale)
        recovery.result(timeout=15)
        stale.result(timeout=15)

    current, _ = store.read(ReleaseFence(resumed).key)
    assert current["status"] == "domain-checked"
    assert current["source_revision"] == installer.lock["source_revision"]
    assert current["rollout_images"] == resumed.receipt["rollout_images"]
    assert resumed.receipt["completed"] == [
        "rollout",
        "private-verification",
        "verification",
    ]
    assert resumed.receipt["migration"] == migration
    assert [call for call in cluster.calls if call[0] == "apply"] == applied
    assert all(call[0] in {"get", "apply", "rollout"} for call in cluster.calls)
    assert not any(
        action in str(call)
        for call in calls
        for action in ("create-workspace", "allocate", "launch")
    )


def test_pre_apply_interruption_refuses_uncertain_drift_without_mutation(
    interrupted_release, monkeypatch
):
    installer, cluster, tools, calls, store, reopen = interrupted_release
    cluster.objects[("Deployment", "skypilot-api")]["spec"]["template"]["spec"][
        "containers"
    ][0]["image"] = "previous@sha256:" + "a" * 64

    def stop_before_apply(selected):
        raise Refusal("interrupted before apply")

    monkeypatch.setattr(installer, "rollout", stop_before_apply)
    with pytest.raises(Refusal, match="interrupted before apply"):
        installer.scoped_release(["domain"], "verified-user")
    assert "rollout_images" not in installer.receipt
    assert not [call for call in cluster.calls if call[0] == "apply"]
    resumed = reopen()
    with pytest.raises(Refusal, match="Rollout does not match"):
        resumed.scoped_release(["domain"], "verified-user")
    assert resumed.receipt["status"] == "failed"
    assert store.read(ReleaseFence(resumed).key)[0]["status"] == "failed"
    assert not [call for call in cluster.calls if call[0] in {"apply", "delete"}]
    assert not [call for call in calls if call[0] in {"http", "apply", "delete"}]
