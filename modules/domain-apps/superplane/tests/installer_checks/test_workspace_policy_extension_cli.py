"""The maintained command binds its source, owner receipt and live verification."""

import copy
from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from installation import workspace_policy_extension_cli as cli
from installation.config import Refusal, digest, identity
from installation.lifecycle_worker import expected_binding
from .test_workspace_policy_extension import make, native, operator, prepared, setup

__all__ = ["native", "prepared", "setup"]


def receipt(f):
    return {
        "status": "runtime-maintenance-complete",
        "installation_id": identity(f.env),
        "environment": copy.deepcopy(f.env),
        "release_lock": copy.deepcopy(f.lock),
        "release_id": digest(f.lock),
        "run_id": "123456789abcdef0",
        "runtime_maintenance": {"state": "observed-paused"},
    }


@pytest.fixture
def context(prepared, tmp_path, monkeypatch):
    f = prepared
    installer, current, created, writes = operator(f, monkeypatch)
    installer.owner = identity(f.env)
    installer.release = digest(f.lock)
    installer.directory = tmp_path
    installer.receipt_path = tmp_path / "receipt.json"
    original_path = tmp_path / "previous-receipt.json"
    original_path.write_text(json.dumps(receipt(f)))
    installer.commands = SimpleNamespace(call=Mock())
    monkeypatch.setattr(cli, "source_revision", Mock(return_value="a" * 40))
    monkeypatch.setattr(cli, "proof", Mock(return_value={"binding_sha256": "b" * 64}))
    monkeypatch.setattr(
        cli.lifecycle_foundations,
        "snapshot",
        Mock(return_value={"uid": "volume-original"}),
    )
    command = {
        "kind": cli.KIND,
        "extension": make(f),
        "source_revision": "a" * 40,
        "installed_receipt": cli.installed_receipt(original_path, installer),
        "binding_sha256": "b" * 64,
        "database": {"revision": "reviewed"},
        "foundations": {"uid": "volume-original"},
        "runtime_image_digests": {},
    }
    return SimpleNamespace(
        f=f,
        installer=installer,
        command=command,
        current=current,
        created=created,
        writes=writes,
        original_path=original_path,
    )


@pytest.mark.parametrize(
    "fault", ["owner", "release", "environment", "active", "lock", "status"]
)
def test_original_receipt_cannot_be_substituted(context, fault):
    c = context
    original = json.loads(c.original_path.read_text())
    if fault == "owner":
        original["installation_id"] = "other"
    elif fault == "release":
        original["release_id"] = "a" * 64
    elif fault == "environment":
        original["environment"]["namespace"] = "other"
    elif fault == "active":
        original["runtime_maintenance"]["state"] = "active"
    elif fault == "lock":
        original["remote_lock"] = {"etag": "held"}
    else:
        original["status"] = "planned"
    c.original_path.write_text(json.dumps(original))
    with pytest.raises(Refusal, match="completed paused receipt"):
        cli.installed_receipt(c.original_path, c.installer)


@pytest.mark.parametrize("fault", ["source", "receipt", "binding", "storage"])
def test_source_original_receipt_binding_and_storage_rechecked(context, fault):
    c = context
    if fault == "source":
        cli.source_revision.return_value = "c" * 40
    elif fault == "receipt":
        c.original_path.write_text(c.original_path.read_text() + "\n")
    elif fault == "binding":
        cli.proof.return_value = {"binding_sha256": "c" * 64}
    else:
        cli.lifecycle_foundations.snapshot.return_value = {"uid": "replacement"}
    with pytest.raises(Refusal):
        cli.reviewed(c.installer, c.command, digest(c.command))
    assert c.writes == []


def test_approval_covers_command_and_closed_runtime_change(context):
    c = context
    changed = copy.deepcopy(c.command)
    changed["extension"]["after"]["api"]["spec"]["replicas"] = 99
    with pytest.raises(Refusal, match="approval"):
        cli.reviewed(c.installer, changed, digest(c.command))
    with pytest.raises(Refusal, match="closed scope"):
        cli.reviewed(c.installer, changed, digest(changed))
    assert not c.writes


def successful_verification(c, monkeypatch, *, report_fault=None, publishing=False):
    value = c.command["extension"]
    target = value["before"] if publishing else value["after"]
    current = copy.deepcopy(target)
    api = current["api"]
    api["metadata"]["generation"] = 2
    api["status"] = {
        "observedGeneration": 2,
        "updatedReplicas": 1,
        "availableReplicas": 1,
    }
    api["spec"]["replicas"] = 1
    # The desired count is already part of the reviewed object in the fixture.
    target["api"]["spec"]["replicas"] = 1
    pod = {
        "kind": "Pod",
        "metadata": {"name": "api-1", "uid": "api-pod-original"},
        "spec": copy.deepcopy(api["spec"]["template"]["spec"]),
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "superplane-api", "ready": True}],
        },
    }
    observed = {
        "policy_sha256": (c.installer.env if publishing else value["next_environment"])[
            "paid_worker"
        ]["lifecycle_policy_sha256"],
        "binding": expected_binding(c.installer.env, c.installer.lock),
        "dispatch": "false",
        "source_revision": c.installer.lock["source_revision"],
        "release_id": c.installer.release,
    }
    if report_fault:
        observed[report_fault] = "wrong"
    c.installer.json = lambda result: json.loads(result.stdout)
    c.installer.kube = Mock(return_value=SimpleNamespace(stdout=json.dumps(observed)))
    monkeypatch.setattr(
        cli.extension,
        "observe_publication" if publishing else "observe",
        Mock(return_value=current),
    )
    monkeypatch.setattr(cli, "api_pods", Mock(return_value=[pod]))
    monkeypatch.setattr(cli, "read", Mock(return_value=copy.deepcopy(pod)))
    monkeypatch.setattr(cli, "verify_rollout", Mock())
    monkeypatch.setattr(cli, "verify_schema", Mock(return_value=c.command["database"]))
    return current, pod


def test_completion_checks_actual_serving_policy_binding_and_source(
    context, monkeypatch
):
    c = context
    successful_verification(c, monkeypatch)
    evidence = cli.verify(c.installer, c.command)
    assert evidence[0]["uid"] == "api-pod-original"
    assert evidence[0]["dispatch"] == "false"
    cli.verify_rollout.assert_called_once()
    assert all(call.args[0] == "exec" for call in c.installer.kube.call_args_list)


@pytest.mark.parametrize(
    "field", ["policy_sha256", "binding", "dispatch", "source_revision", "release_id"]
)
def test_serving_process_mismatch_prevents_completion(context, monkeypatch, field):
    c = context
    successful_verification(c, monkeypatch, report_fault=field)
    with pytest.raises(Refusal, match="Serving API"):
        cli.verify(c.installer, c.command)


@pytest.mark.parametrize(
    "fault", ["pod-replaced", "mixed-rollout", "pod-count", "schema"]
)
def test_independent_verification_refuses_unsettled_runtime(
    context, monkeypatch, fault
):
    c = context
    current, pod = successful_verification(c, monkeypatch)
    if fault == "pod-replaced":
        cli.read.return_value["metadata"]["uid"] = "replacement"
    elif fault == "mixed-rollout":
        cli.verify_rollout.side_effect = Refusal("wrong serving image")
    elif fault == "pod-count":
        cli.api_pods.return_value = [pod, copy.deepcopy(pod)]
    else:
        cli.verify_schema.return_value = {"revision": "changed"}
    with pytest.raises(Refusal):
        cli.verify(c.installer, c.command)


def test_completed_bundle_waits_for_independent_verification_and_lock_release(
    context, monkeypatch
):
    c = context
    c.installer.receipt.pop("remote_lock")
    lock = {"etag": "original-lock"}

    @contextmanager
    def exclusive():
        c.installer.receipt["remote_lock"] = lock
        try:
            yield
        except BaseException:
            c.installer.receipt["status"] = "recovery-required"
            raise
        else:
            c.installer.receipt.pop("remote_lock")

    c.installer.exclusive = exclusive
    real_kube = c.installer.kube
    c.installer.kube = (
        lambda *args, **kwargs: None
        if args[0] == "rollout"
        else real_kube(*args, **kwargs)
    )
    monkeypatch.setattr(
        cli, "verify", Mock(side_effect=Refusal("rollout verification incomplete"))
    )
    with pytest.raises(Refusal, match="verification incomplete"):
        cli.apply(c.installer, c.command, digest(c.command))
    assert c.installer.receipt["remote_lock"] == lock
    assert c.installer.receipt["status"] == "recovery-required"
    assert not (c.installer.directory / "policy-extension-bundle.json").exists()
    assert c.writes == ["create", "worker", "api"]
    # Ordinary original-owner recovery releases the lock before continuation.
    c.installer.receipt.pop("remote_lock")
    cli.verify.side_effect = None
    cli.verify.return_value = [{"uid": "verified-api"}]
    cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == ["create", "worker", "api"]
    bundle = json.loads(
        (c.installer.directory / "policy-extension-bundle.json").read_text()
    )
    assert bundle["receipt"]["status"] == "workspace-policy-extension-complete"
    assert not bundle["receipt"].get("remote_lock")
    assert bundle["receipt"]["workspace_policy_extension"]["api"]["state"] == "observed"
    assert bundle["plan"] == c.command["extension"]


def test_pure_policy_enforces_original_request_derivation(prepared):
    prepared.arguments["request_id"] = "c563e185-0b19-44bd-a833-0641a1f8a6f3"
    with pytest.raises(Refusal, match="original request"):
        make(prepared)


def test_changed_local_binding_is_not_an_implicit_update(prepared):
    prepared.before["binding"]["data"]["binding.json"] = "{}"
    with pytest.raises(Refusal, match="worker binding"):
        make(prepared)


@pytest.mark.parametrize("wrong_worker", [False, True])
def test_candidate_is_parsed_by_actual_packages_without_worker_authority(
    context, monkeypatch, wrong_worker
):
    from workspace_provisioning.lifecycle_policy import policy_digest, select_policy

    c = context
    value = c.command["extension"]
    document = json.loads(value["new_configmap"]["data"]["lifecycle.json"])
    org = c.installer.env["org_id"]
    expected = {
        "default": policy_digest(select_policy(document, org)),
        "workspaces": {
            w: policy_digest(select_policy(document, org, w))
            for w in document["workspace_policies"][org]
        },
    }
    pod = {"metadata": {"name": "installed-api"}, "status": {"phase": "Running"}}
    monkeypatch.setattr(cli, "api_pods", Mock(return_value=[pod]))
    monkeypatch.setattr(
        cli, "runtime_digests", Mock(return_value=["sha256:" + "f" * 64])
    )
    c.installer.kube = Mock(return_value=SimpleNamespace(stdout=json.dumps(expected)))
    c.installer.json = lambda result: json.loads(result.stdout)
    c.installer.commands.call.return_value = SimpleNamespace(
        stdout=json.dumps({} if wrong_worker else expected)
    )
    if wrong_worker:
        with pytest.raises(Refusal, match="worker policy schema"):
            cli.policy_compatibility(c.installer, value)
    else:
        result = cli.policy_compatibility(c.installer, value)
        assert result["policy_digests"] == expected
    args, kwargs = c.installer.commands.call.call_args
    command = args[0]
    assert command[:3] == ["docker", "run", "--rm"]
    assert {
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--user=10001:10001",
    } <= set(command)
    assert not any(
        v.startswith(("--mount", "--volume", "--env")) or v in {"-v", "-e"}
        for v in command
    )
    assert kwargs["data"] == json.dumps({"policy": document, "org_id": org})


def test_locally_paused_closed_unknown_operation_does_not_bypass_native_preparation(
    context,
):
    c = context
    # Local worker/pod quiescence alone does not settle an outstanding protected
    # operation. The real prepared route refuses closed/unknown Oregon history.
    cli.proof.side_effect = Refusal(
        "paid worker preparation has outstanding operations"
    )
    with pytest.raises(Refusal, match="outstanding operations"):
        cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == []
    assert not (c.installer.directory / "policy-extension-bundle.json").exists()
