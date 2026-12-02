"""Inert publication cannot switch consumers or stand in for native admission."""

import copy
from contextlib import contextmanager
import json
from unittest.mock import Mock

import pytest

from installation import workspace_policy_extension as extension
from installation import workspace_policy_extension_cli as cli
from installation.config import Refusal, digest
from installation.lifecycle_worker import expected_binding
from .test_workspace_policy_extension import (
    consumer,
    make,
    native,
    operator,
    prepared,
    setup,
)
from .test_workspace_policy_extension_cli import (
    context,
    receipt,
    successful_verification,
)

__all__ = ["context", "native", "prepared", "setup"]


def publication(c, monkeypatch):
    c.command["kind"] = cli.PUBLICATION_KIND
    c.command["binding_sha256"] = digest(
        expected_binding(c.installer.env, c.installer.lock)
    )
    c.installer.receipt = {
        **receipt(c.f),
        "status": "planned",
        "command_plan_sha256": digest(c.command),
        "reviewed_plan_sha256": digest(c.command["extension"]),
    }
    cli.proof.side_effect = Refusal("outstanding native operation")

    @contextmanager
    def exclusive():
        c.installer.receipt["remote_lock"] = {"etag": "original-lock"}
        try:
            yield
        except BaseException:
            c.installer.receipt["status"] = "recovery-required"
            raise
        else:
            c.installer.receipt.pop("remote_lock")

    c.installer.exclusive = exclusive
    monkeypatch.setattr(cli, "verify", Mock(return_value=[{"uid": "original-api"}]))
    return c


def test_publication_only_creates_map_despite_unsettled_native_history(
    context, monkeypatch
):
    c = publication(context, monkeypatch)
    original = copy.deepcopy(c.current)
    cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == ["create"]
    assert c.current == original
    cli.proof.assert_not_called()
    bundle = json.loads(
        (c.installer.directory / "policy-publication-bundle.json").read_text()
    )
    assert bundle["receipt"]["status"] == "workspace-policy-published-unconsumed"
    assert not bundle["receipt"].get("remote_lock")
    assert not (c.installer.directory / "next-environment.json").exists()
    assert not (c.installer.directory / "policy-extension-bundle.json").exists()
    with pytest.raises(Refusal, match="completed paused receipt"):
        cli.installed_receipt(
            c.installer.directory / "policy-publication-bundle.json", c.installer
        )


def test_lost_publication_response_reconciles_without_duplicate_create(
    prepared, monkeypatch
):
    value = make(prepared)
    installer, current, _, writes = operator(
        prepared, monkeypatch, lose_response="create"
    )
    original = copy.deepcopy(current)
    with pytest.raises(RuntimeError, match="response lost"):
        extension.publish_locked(installer, value, digest(value), guard=Mock())
    assert installer.receipt[extension.PUBLICATION]["state"] == "create-pending"
    extension.publish_locked(installer, value, digest(value), guard=Mock())
    assert writes == ["create"] and current == original
    assert installer.receipt[extension.PUBLICATION]["state"] == "published-unconsumed"


@pytest.mark.parametrize(
    "fault", ["lock", "source", "binding", "storage", "refs", "forged-plan"]
)
def test_publication_refuses_drift_before_effect(context, monkeypatch, fault):
    c = publication(context, monkeypatch)
    if fault == "lock":
        c.installer.reconcile_lock_attempt.return_value = {"etag": "other"}
    elif fault == "source":
        cli.source_revision.return_value = "f" * 40
    elif fault == "binding":
        c.current["binding"]["data"]["binding.json"] = "{}"
    elif fault == "storage":
        cli.lifecycle_foundations.snapshot.return_value = {"uid": "other"}
    elif fault == "refs":
        c.current["worker"] = copy.deepcopy(c.command["extension"]["after"]["worker"])
    else:
        c.command["extension"]["after"]["api"]["spec"]["replicas"] = 99
    with pytest.raises(Refusal):
        cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == []


@pytest.mark.parametrize("kind", ["Deployment", "Pod", "Job"])
def test_no_live_consumer_may_reference_published_name(context, monkeypatch, kind):
    c = publication(context, monkeypatch)
    row = consumer(
        kind, phase="Running" if kind == "Pod" else None, active=kind == "Job"
    )
    extension.pod_spec(row)["volumes"][0]["configMap"]["name"] = c.command["extension"][
        "new_configmap"
    ]["metadata"]["name"]
    c.installer.census.append(row)
    with pytest.raises(Refusal, match="live consumer"):
        cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == []


def test_failed_independent_verification_keeps_lock_and_no_completion_bundle(
    context, monkeypatch
):
    c = publication(context, monkeypatch)
    cli.verify.side_effect = Refusal("serving policy changed")
    with pytest.raises(Refusal, match="serving policy"):
        cli.apply(c.installer, c.command, digest(c.command))
    assert c.writes == ["create"]
    assert c.installer.receipt["remote_lock"]
    assert not (c.installer.directory / "policy-publication-bundle.json").exists()


def test_publication_verifies_original_serving_policy(context, monkeypatch):
    c = context
    c.command["kind"] = cli.PUBLICATION_KIND
    c.command["binding_sha256"] = digest(
        expected_binding(c.installer.env, c.installer.lock)
    )
    cli.proof.side_effect = Refusal("outstanding native operation")
    successful_verification(c, monkeypatch, publishing=True)
    evidence = cli.verify(c.installer, c.command)
    assert (
        evidence[0]["policy_sha256"]
        == c.installer.env["paid_worker"]["lifecycle_policy_sha256"]
    )
    cli.proof.assert_not_called()


def test_publication_never_authorizes_switch_and_fresh_proof_still_required(
    context, monkeypatch
):
    c = publication(context, monkeypatch)
    cli.apply(c.installer, c.command, digest(c.command))
    path = c.installer.directory / "policy-publication-bundle.json"
    switch = copy.deepcopy(c.command)
    switch["kind"] = cli.KIND
    switch["publication"] = cli.publication_receipt(path, c.installer)
    with pytest.raises(Refusal, match="outstanding native operation"):
        cli.apply(c.installer, switch, digest(switch))
    assert c.writes == ["create"]
    assert c.current["api"] == c.f.before["api"]
    assert c.current["worker"] == c.f.before["worker"]


@pytest.mark.parametrize("fault", ["uid", "bytes", "owner", "locked", "receipt-file"])
def test_fresh_switch_refuses_changed_publication(context, monkeypatch, fault):
    c = publication(context, monkeypatch)
    cli.apply(c.installer, c.command, digest(c.command))
    path = c.installer.directory / "policy-publication-bundle.json"
    switch = copy.deepcopy(c.command)
    switch["kind"] = cli.KIND
    switch["publication"] = cli.publication_receipt(path, c.installer)
    cli.proof.side_effect = None
    cli.proof.return_value = {"binding_sha256": switch["binding_sha256"]}
    created = next(iter(c.created.values()))
    if fault == "uid":
        created["metadata"]["uid"] = "replacement"
    elif fault == "bytes":
        created["data"]["lifecycle.json"] += " "
    elif fault == "owner":
        created["metadata"]["labels"] = {}
    elif fault == "receipt-file":
        path.write_text(path.read_text() + "\n")
    else:
        bundle = json.loads(path.read_text())
        bundle["receipt"]["remote_lock"] = {"etag": "unreleased"}
        path.write_text(json.dumps(bundle))
    with pytest.raises(Refusal):
        cli.apply(c.installer, switch, digest(switch))
    assert c.writes == ["create"]


def test_fresh_full_plan_consumes_exact_publication_without_recreating(
    context, monkeypatch
):
    c = publication(context, monkeypatch)
    cli.apply(c.installer, c.command, digest(c.command))
    bundle = c.installer.directory / "policy-publication-bundle.json"
    cli.proof.side_effect = None
    cli.proof.return_value = {"binding_sha256": "b" * 64}
    monkeypatch.setattr(
        cli, "verify_schema", Mock(return_value={"revision": "reviewed"})
    )
    monkeypatch.setattr(
        cli, "policy_compatibility", Mock(return_value={"verified": True})
    )
    monkeypatch.setattr(
        cli, "runtime_digests", Mock(return_value=["sha256:" + "a" * 64])
    )
    monkeypatch.setattr(cli, "verify_rollout", Mock())
    switch = cli.prepare(
        c.installer, c.original_path, publication_bundle=bundle, **c.f.arguments
    )
    assert switch["kind"] == cli.KIND
    assert switch["publication"]["configmap_uid"] == "new-map-uid"
    assert switch["binding_scope"] == "native-prepared"
    # A switch starts a distinct, freshly reviewed run/receipt.
    c.installer.receipt = {**receipt(c.f), "status": "planned"}
    real_kube = c.installer.kube
    c.installer.kube = (
        lambda *args, **kwargs: None
        if args[0] == "rollout"
        else real_kube(*args, **kwargs)
    )
    cli.apply(c.installer, switch, digest(switch))
    assert c.writes == ["create", "worker", "api"]
    assert c.installer.receipt["status"] == "workspace-policy-extension-complete"
    assert cli.proof.call_count >= 4


def test_publication_planning_is_read_only_and_does_not_request_native_proof(
    context, monkeypatch
):
    c = context
    cli.proof.side_effect = Refusal("outstanding native operation")
    monkeypatch.setattr(
        cli, "verify_schema", Mock(return_value={"revision": "reviewed"})
    )
    monkeypatch.setattr(
        cli, "policy_compatibility", Mock(return_value={"verified": True})
    )
    monkeypatch.setattr(
        cli, "runtime_digests", Mock(return_value=["sha256:" + "a" * 64])
    )
    monkeypatch.setattr(cli, "verify_rollout", Mock())
    value = cli.prepare(
        c.installer, c.original_path, publish_only=True, **c.f.arguments
    )
    assert value["kind"] == cli.PUBLICATION_KIND
    assert value["binding_scope"] == "local-installed-projection-only"
    assert c.writes == []
    cli.proof.assert_not_called()


def test_cli_publish_flag_plans_without_requiring_a_publication_bundle(
    context, monkeypatch
):
    c = context
    base = c.installer.directory
    for name, value in (
        ("environment", c.f.env),
        ("release", c.f.lock),
        ("candidate", c.f.candidate),
    ):
        (base / (name + ".json")).write_text(json.dumps(value))
    monkeypatch.setattr(cli, "Installer", Mock(return_value=c.installer))
    monkeypatch.setattr(cli, "validate", Mock())
    monkeypatch.setattr(
        cli, "verify_schema", Mock(return_value={"revision": "reviewed"})
    )
    monkeypatch.setattr(
        cli, "policy_compatibility", Mock(return_value={"verified": True})
    )
    monkeypatch.setattr(
        cli, "runtime_digests", Mock(return_value=["sha256:" + "a" * 64])
    )
    monkeypatch.setattr(cli, "verify_rollout", Mock())
    cli.proof.side_effect = Refusal("outstanding native operation")
    c.installer.target = Mock()
    c.installer.run_id = "123456789abcdef0"
    c.installer.receipt["status"] = "initialized"
    output = base / "cli-publication"
    shared = [
        "--environment",
        str(base / "environment.json"),
        "--release-lock",
        str(base / "release.json"),
        "--output",
        str(output),
    ]
    result = cli.main(
        [
            *shared,
            "--plan",
            "--publish-only",
            "--installed-receipt",
            str(c.original_path),
            "--policy-json",
            str(base / "candidate.json"),
            "--request-id",
            c.f.arguments["request_id"],
            "--workspace-id",
            c.f.arguments["workspace_id"],
            "--configmap-name",
            c.f.arguments["configmap_name"],
        ]
    )
    assert result == 0
    command = json.loads((output / cli.PLAN).read_text())
    assert command["kind"] == cli.PUBLICATION_KIND
    assert c.installer.receipt["mode"] == "workspace-policy-publication"
    assert c.writes == []
    cli.proof.assert_not_called()
    # Execution must use the saved kind; flags cannot change it on continuation.
    cli.Installer.reset_mock()
    assert (
        cli.main(
            [
                *shared,
                "--apply",
                "--publish-only",
                "--approved-plan-sha256",
                digest(command),
            ]
        )
        == 2
    )
    cli.Installer.assert_not_called()
