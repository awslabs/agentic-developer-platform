"""Recover the original fenced attempt using only remotely retained state."""

import copy
import shutil

import pytest

from installation.config import Refusal
from installation.recovery_journal import RecoveryJournal, retain
from installation.release_fence import ReleaseFence
from installation.runner import Installer
from . import test_release_fence, test_scoped_release


@pytest.fixture
def retained(tmp_path, environment, release, monkeypatch):
    installer, cluster, tools, calls = test_scoped_release.verified_scoped.__wrapped__(
        tmp_path / "runner", environment, release, monkeypatch
    )
    store = test_release_fence.Store()
    store.attach(installer)
    retain(installer)
    installer.begin_promotion(["api", "domain"])
    installer.receipt["completed"] = ["migration"]
    installer.save()
    return installer, cluster, store, tools, calls


def test_runner_loss_resumes_from_remote_journal_without_reapplying(retained, tmp_path):
    installer, cluster, store, tools, _ = retained

    def stopped():
        raise SystemExit("runner lost after rollout")

    installer.private_services = stopped
    with pytest.raises(SystemExit):
        installer.scoped_release(["api"], "verified-user")
    run_id = installer.run_id
    original = copy.deepcopy(installer.receipt)
    remote, _ = store.read(installer.recovery_journal.key)
    assert remote == original
    assert remote["objects"] and remote["lock_attempt"] and remote["release_lock"]
    shutil.rmtree(installer.directory)
    output = tmp_path / "replacement-runner"
    output.mkdir(mode=0o700)
    recovered = Installer(installer.env, installer.lock, output)
    recovered.verify_deployment_identity = lambda: None
    recovered.aws = store.aws
    recovered.read_s3_json = store.read
    recovered.kube = installer.kube
    tools.installer = recovered
    journal = RecoveryJournal(recovered, run_id)
    journal.restore(run_id)
    assert {
        key: value
        for key, value in recovered.receipt.items()
        if key != "recovery_attempt"
    } == original
    assert recovered.reconcile_lock_attempt() == original["remote_lock"]
    recovered.begin_promotion(["api", "domain"])
    effects = [call for call in cluster.calls if call[0] in {"apply", "create"}]
    recovered.scoped_release(["api"], "verified-user")
    with pytest.raises(Refusal, match="target/runtime readiness"):
        ReleaseFence(recovered).finalize(["api", "domain"])
    assert [call for call in cluster.calls if call[0] in {"apply", "create"}] == effects
    assert recovered.receipt["completed"] == [
        "migration",
        "rollout",
        "private-verification",
        "verification",
    ]
    assert store.read(journal.key)[0]["status"] != "installed-and-verified"
    assert store.read(ReleaseFence(recovered).key)[0]["status"] == "domain-checked"
    assert store.read(installer.lock_key)[0]["run_id"] == run_id


def test_journal_reconciles_lost_write_ack_and_refuses_replacement(retained):
    installer, _, store, _, _ = retained
    journal = installer.recovery_journal
    store.lost_response = True
    installer.receipt["stage"] = "rollout"
    installer.save()
    assert store.read(journal.key)[0] == installer.receipt
    current, _ = store.read(journal.key)
    store.objects[journal.key] = ({**current, "status": "foreign"}, '"foreign"')
    with pytest.raises(Refusal, match="outcome unknown"):
        installer.save()


def test_remote_restore_requires_exact_original_target_and_stopped_run(
    retained, tmp_path
):
    installer, _, store, _, _ = retained
    output = tmp_path / "restore"
    output.mkdir()
    recovered = Installer(installer.env, installer.lock, output)
    recovered.verify_deployment_identity = lambda: None
    recovered.aws, recovered.read_s3_json = store.aws, store.read
    journal = RecoveryJournal(recovered, installer.run_id)
    with pytest.raises(Refusal, match="confirmed stopped"):
        journal.restore("f" * 16)
    previous, etag = store.read(journal.key)
    previous["environment"]["namespace"] = "wrong-target"
    store.objects[journal.key] = (previous, etag)
    with pytest.raises(Refusal, match="exact original environment"):
        journal.restore(installer.run_id)
