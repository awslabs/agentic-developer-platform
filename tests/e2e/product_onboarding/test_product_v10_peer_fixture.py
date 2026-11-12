"""Offline fixture lifecycle checks; these are not deployed peer acceptance."""

import json
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding import product_operation_observer, product_v10_live, product_v10_peer


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("E2E_SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("PRODUCT_SUITE_ID", "pass-1-peer")
    calls = []
    observed = {"resource": {"membership_status": "active", "role": "member"}}
    fault = {"restore": False}

    def revoke(_state):
        calls.append("revoke")
        observed["resource"]["membership_status"] = "revoked"

    def restore(_state):
        calls.append("restore")
        if fault["restore"]:
            raise RuntimeError("restore failed")
        observed["resource"]["membership_status"] = "active"

    membership = SimpleNamespace(baseline=lambda: deepcopy(observed), read=lambda: deepcopy(observed),
        shape=lambda value: {"role": value["resource"]["role"]}, revoke=revoke, restore=restore)
    owner = {"access_token": "owner-test-session"}
    run = {"fixture": {"run_id": "product-42-1", "source_revision": "a" * 40, "product_id": "product", "project_id": "project",
                       "nonmember": {"access_token": "foreign-test-session"}, "owner": owner},
           "provider": SimpleNamespace(membership=membership, state=object()), "page": object(), "requirements_revision": "c" * 40,
           "record": SimpleNamespace(cli_events=[]), "create_ui_session": lambda: ({"id": "session"}, "guidance")}

    @contextmanager
    def owned():
        calls.append("create")
        try:
            yield run
        finally:
            calls.append("cleanup")

    monkeypatch.setattr(product_v10_live, "journeys_fixture", lambda _: {"journeys": {"idea": owned}, "expected_cli_hashes": {"adp": "b" * 64}})
    operations = [{"id": "stored-operation"}]
    monkeypatch.setattr(product_operation_observer, "operation_inventory", lambda *_args: deepcopy(operations))
    monkeypatch.setattr(product_v10_peer, "show_peer_availability", lambda *_args: {"text": "observed UI reasons"})
    monkeypatch.setattr(product_v10_peer, "resume_peer_session", lambda *_args: {"id": "session"})
    return SimpleNamespace(calls=calls, observed=observed, fault=fault, operations=operations, directory=tmp_path)


def test_peer_fixture_observes_membership_operations_and_ui_then_cleans_up(setup):
    owner = product_v10_peer.peer_fixture(object())
    run = next(owner)
    assert run["fixture"]["foreign"]["access_token"] == "foreign-test-session"
    assert run["fixture"]["revoked"] is run["fixture"]["owner"]
    assert run["create_ui_session"]() == {"id": "session"}
    before = run["observe_effects"]()
    with run["revoked_access"]():
        assert setup.observed["resource"]["membership_status"] == "revoked"
    after = run["observe_effects"]()
    assert before["operations"] == after["operations"] == setup.operations
    assert before["observation_ref"] != after["observation_ref"]
    assert run["resume_ui_session"]("session") == {"id": "session"}
    owner.close()
    assert setup.calls == ["create", "revoke", "restore", "cleanup"]
    retained = json.loads((setup.directory / "product-42-1-peer-observations.json").read_text())
    assert retained["operations"] == [before, after]
    assert retained["requirements_revision"] == "c" * 40 and retained["suite_id"] == "pass-1-peer"
    assert [item["phase"] for item in retained["membership"]] == ["before", "revoked", "restored"]
    assert retained["browser"] == [{"text": "observed UI reasons"}, {"resumed_session": {"id": "session"}}]


def test_peer_request_failure_restores_membership_before_cleanup(setup):
    owner = product_v10_peer.peer_fixture(object())
    run = next(owner)
    with pytest.raises(RuntimeError, match="request failed"), run["revoked_access"]():
        raise RuntimeError("request failed")
    owner.close()
    assert setup.observed["resource"]["membership_status"] == "active"
    assert setup.calls == ["create", "revoke", "restore", "cleanup"]


def test_failed_restoration_is_retained_and_cannot_pass(setup):
    owner = product_v10_peer.peer_fixture(object())
    run = next(owner)
    setup.fault["restore"] = True
    with pytest.raises(RuntimeError, match="restore failed"), run["revoked_access"]():
        pass
    owner.close()
    retained = json.loads((setup.directory / "product-42-1-peer-observations.json").read_text())
    assert [item["phase"] for item in retained["membership"]] == ["before", "revoked"]
    assert setup.calls[-1] == "cleanup"
