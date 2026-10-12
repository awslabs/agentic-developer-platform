"""Offline guards for the assistant harness's Dev Box journey."""

import importlib
from pathlib import Path

import pytest

from tests.e2e.cli_uplift import bundle, cases, config, stages


@pytest.fixture
def journey(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "e2e/cli_uplift/remote"))
    module = importlib.import_module("dev_box_lifecycle")
    monkeypatch.setattr(module.assistant_isolation_clients, "fixture_sessions", lambda _cfg: {"a1": object(), "b1": object()})
    monkeypatch.setattr(module.assistant_isolation_clients, "verify_identities", lambda *_args: None)
    return module, {
        "evaluation_id": "synthetic-run", "work_dir": str(tmp_path),
        "gateway_url": "https://example.invalid",
        "dev_box_lifecycle": {"approved": True, "template": "assistant", "profile": "crew"},
    }


def test_dev_box_case_requires_explicit_fixture_and_shipped_driver():
    assert stages.JOURNEY_DRIVERS["E51"] == "dev_box_lifecycle"
    assert "dev_box_lifecycle" in bundle.purposes()
    matrix = cases.new_matrix(("assistant",))
    blocked = cases.block_missing_fixtures(matrix, {cases.EC2, cases.COGNITO, cases.PLATFORM, cases.ASSISTANT_USERS})
    assert blocked["E51"] == [cases.DEV_BOX_LIFECYCLE]
    assert matrix["E51"]["status"] == cases.BLOCKED


def test_live_fixture_checks_exact_account_region_and_budget():
    from tests.unit.test_cli_uplift import config_fixture

    baseline = config.validate(config_fixture())
    lifecycle = {
        "approved": True, "account": baseline["platform_account"],
        "region": baseline["region"], "template": "assistant", "profile": "crew",
        "approved_budget_usd": 1,
    }
    assert config.validate(config_fixture(dev_box_lifecycle=lifecycle))["dev_box_lifecycle"] == lifecycle
    for alteration in (
        {"account": baseline["destination_account"]},
        {"region": "us-west-2"},
        {"approved_budget_usd": baseline["daily_budget_usd"] + 1},
        {"approved_budget_usd": True},
    ):
        with pytest.raises(config.ConfigError, match="target identity|budget"):
            config.validate(config_fixture(dev_box_lifecycle={**lifecycle, **alteration}))


def test_dev_box_journey_requires_approval_before_any_request(journey, monkeypatch):
    module, config = journey
    config["dev_box_lifecycle"]["approved"] = False
    monkeypatch.setattr(module, "request", lambda *_args, **_kwargs: pytest.fail("Unapproved live mutation"))
    with pytest.raises(module.common.RemoteError, match="approved"):
        module.execute(config, {})


def test_api_only_journey_cannot_report_live_qualification():
    matrix = cases.new_matrix(("assistant",))
    for case_id in matrix:
        if case_id != "E51":
            cases.record(matrix, case_id, cases.BLOCKED)

    context = {
        "document": {"instance_id": "i-synthetic"},
        "matrix": matrix, "fault": "none", "transcript": [], "correlation": {},
        "record": lambda case_id, status, detail: cases.record(matrix, case_id, status, detail),
    }
    ports = {"journey": lambda purpose: (
        lambda _instance, _ctx: {"success": True, "detail": {"two_owners": True}}
    ) if purpose == "dev_box_lifecycle" else None}
    stages.journeys_stage({"region": "us-east-1"}, ports)(context)
    assert matrix["E51"]["status"] == cases.BLOCKED
    assert "provider" in matrix["E51"]["detail"]["reason"]


def test_two_owner_journey_checks_operation_identity_disk_and_release(journey, monkeypatch):
    module, config = journey
    actions = []

    def fake_request(_gateway, session, path, *, method="GET", body=None, key=None):
        if method == "POST":
            actor = "a1" if len(actions) < 6 else "b1"
            action = path.split("/")[-1] if path != "/cloud-desktops" else "setup"
            actions.append((actor, action, key, body))
            return 202, {"desktop_id": "box-" + actor, "operation_id": "op-" + str(len(actions))}
        if "/operations/" in path:
            box, operation = path.split("/")[2], path.split("/")[-1]
            return 200, {"desktop_id": box, "operation_id": operation, "status": "succeeded"}
        if path.startswith("/cloud-desktops/box-"):
            actor = path.split("/")[2].removeprefix("box-")
            if session is sessions["b1" if actor == "a1" else "a1"]:
                return 404, None
            if path.endswith("/resources"):
                deleted = any(entry[0] == actor and entry[1] == "release" for entry in actions)
                return 200, {"items": [{"resource_kind": "workspace_disk", "provider_resource_id": "vol-" + actor,
                                         "encrypted": True, "deletion_state": "verified_deleted" if deleted else "present"}]}
        return 200, {}

    sessions = {"a1": object(), "b1": object()}
    monkeypatch.setattr(module.assistant_isolation_clients, "fixture_sessions", lambda _cfg: sessions)
    monkeypatch.setattr(module, "request", fake_request)
    evidence = {}
    module.execute(config, evidence)
    assert evidence["detail"]["two_owners"] is True
    assert len(evidence["detail"]["operation_ids"]) == 12
    assert [action for _, action, _, _ in actions] == ["setup", "stop", "start", "stop", "replace", "release"] * 2
    assert all(key for _, _, key, _ in actions)
    with pytest.raises(module.common.RemoteError, match="prior intent"):
        module.execute(config, {})


def test_foreign_owner_access_fails_closed(journey, monkeypatch):
    module, config = journey

    def fake_request(_gateway, _session, path, *, method="GET", **_kwargs):
        if method == "POST":
            return 202, {"desktop_id": "box-one", "operation_id": "op-one"}
        if "/operations/" in path:
            return 200, {"desktop_id": "box-one", "operation_id": "op-one", "status": "succeeded"}
        return 200, {}

    monkeypatch.setattr(module, "request", fake_request)
    with pytest.raises(module.common.RemoteError, match="Another owner"):
        module.execute(config, {})
