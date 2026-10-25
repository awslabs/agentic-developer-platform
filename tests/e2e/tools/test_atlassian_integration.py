"""Isolated release-recovery scenarios; these are not deployed acceptance."""

import copy
from pathlib import Path

import pytest
import yaml

from modules.tools.scripts.reconcile_release import reconcile
from modules.tools.scripts.release_scope import operator_sequence
from modules.tools.scripts.release_window import verify_window
from tests.e2e.tools.atlassian_integration import RecoveryFixture, client_schema_loading
from tests.e2e.tools.test_release_window import (
    ACCOUNT,
    DIGEST,
    IMAGE,
    PATHS,
    SOURCE,
    fixture as base_release_fixture,
    four_route_fixture,
)


CONNECTORS = ("atlassian", "github", "slack", "jira")
CANDIDATE = {"tool-adapters": {"image": DIGEST, "configuration": DIGEST}}


def test_client_schema_loading_keeps_two_separate_unqualified_reports(monkeypatch):
    monkeypatch.setattr("tests.e2e.tools.atlassian_integration.shutil.which",
                        lambda name: None if name == "claude" else "/isolated/bin/codex")
    definitions = [{"name": "jira___get_issue", "inputSchema": {"type": "object"}}]
    reports = [client_schema_loading(client, definitions, "jira___get_issue", {"isError": False})
               for client in ("claude-code", "codex")]
    assert [report["client"] for report in reports] == ["claude-code", "codex"]
    assert all(report["model_facing"]["before"] is None for report in reports)
    assert all(report["installed_client"]["invocation"] == "not-run" for report in reports)
    assert [report["installed_client"]["binary_presence"] for report in reports] == [
        "unavailable", "present-unverified"]
    assert all(report["installed_client"]["native_schema_deferral"] == "unverified" for report in reports)
    assert all(report["loading_mode"] == "bounded-eager-named-tools" for report in reports)


@pytest.mark.parametrize("damage", ("unknown-client", "missing-tool", "failed-call", "oversized", "duplicate"))
def test_client_schema_loading_rejects_invalid_fixture_proof(damage):
    definitions = [{"name": "jira___get_issue", "inputSchema": {"type": "object"}}]
    client = "codex"
    named = "jira___get_issue"
    call = {"isError": False}
    if damage == "unknown-client":
        client = "other"
    elif damage == "missing-tool":
        named = "jira___missing"
    elif damage == "failed-call":
        call = {"isError": True}
    elif damage == "oversized":
        definitions[0]["description"] = "x" * (128 * 1024)
    else:
        definitions.append(definitions[0])
    with pytest.raises(ValueError):
        client_schema_loading(client, definitions, named, call)


def generated(tmp_path):
    previous = four_route_fixture("legacy")
    fixture = RecoveryFixture.generate(
        tmp_path,
        previous,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    return fixture, previous


def decision(previous, fixture, run):
    result = reconcile(
        operator_sequence(["modules/tools/adapters/deploy.py"]),
        SOURCE,
        SOURCE,
        CANDIDATE,
        [run],
        [],
        lambda older, newer: older == newer,
        environment="dev",
        account=ACCOUNT,
        previous={
            "manifest": previous,
            "readback": fixture.readback,
            "gateway_image": IMAGE,
            "facade_image": IMAGE,
        },
    )
    return result["decisions"][0]["action"]


def test_release_recovery(tmp_path):
    fixture, previous = generated(tmp_path)
    original = fixture.state()
    expected_routes = {
        name: {"target_id": name + "-target", "backend": "legacy", "digest": DIGEST}
        for name in CONNECTORS
    }
    assert original["runtime"]["route_group"]["routes"] == expected_routes
    assert set(original["credentials"]) == {"legacy", "v2"}
    assert len(set(original["credentials"].values())) == 2
    assert original["pending"][0]["status"] == "unknown"
    assert fixture.directory.stat().st_mode & 0o077 == 0
    run = {
        "workflow": "tools-platform-deploy.yml",
        "head_sha": SOURCE,
        "id": 18,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "status": "in_progress",
        "conclusion": None,
        "inputs": {
            "mode": "release",
            "stage": "tool-adapters",
            "adp_correlation": "orch:12345678-1234-1234-1234-123456789012",
        },
    }

    fixture.interrupt("jira", "sha256:" + "e" * 64)
    restarted = RecoveryFixture(
        fixture.directory,
        previous,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    interrupted = restarted.state()
    assert interrupted["runtime"]["route_group"]["status"] == "fenced"
    assert interrupted["runtime"]["route_group"]["generation"] == 3
    assert (
        interrupted["runtime"]["route_group"]["routes"]["jira"]["backend"] == "adapter"
    )
    with pytest.raises(ValueError, match="restored and checked"):
        restarted.reopen()
    for field in ("credentials", "pending", "registrations"):
        assert interrupted[field] == original[field]
    with pytest.raises(ValueError, match="independent runtime readback changed"):
        verify_window(
            previous,
            restarted.readback,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
    assert decision(previous, restarted, run) == "blocked"
    run.update(status="completed", conclusion="failure")
    assert decision(previous, restarted, run) == "blocked"
    assert restarted.cleanup() == {
        "status": "blocked",
        "reason": "Prior routes or retained authority differ",
    }

    restarted.restore()
    restored = restarted.state()
    assert restored["runtime"]["route_group"]["routes"] == expected_routes
    assert restored["runtime"]["route_group"]["status"] == "fenced"
    assert restored["runtime"]["route_group"]["generation"] == 3
    assert {
        key: restored[key] for key in ("credentials", "pending", "registrations")
    } == {key: original[key] for key in ("credentials", "pending", "registrations")}
    assert decision(previous, restarted, run) == "blocked"
    assert restarted.cleanup()["status"] == "blocked"
    assert restarted.reopen() == 4
    rollback = copy.deepcopy(previous)
    rollback["route_group"]["generation"] = 4
    with pytest.raises(ValueError, match="independent runtime readback changed"):
        verify_window(
            previous,
            restarted.readback,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
    report = verify_window(
        rollback,
        restarted.readback,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    assert report["source_revision"] == SOURCE
    assert decision(previous, restarted, run) == "blocked"
    assert decision(rollback, restarted, run) == "protected-apply-required"
    assert restarted.cleanup()["status"] == "blocked"
    assert restarted.directory.exists()
    operation = original["pending"][0]["id"]
    assert restarted.cleanup({operation: 0}) == {
        "status": "cleaned",
        "provider_writes": 0,
        "observed_effects": {operation: 0},
    }
    assert not restarted.directory.exists()


@pytest.mark.parametrize(
    "damage", ("route", "credential", "pending", "registration", "owner")
)
def test_recovery_cleanup_refuses_changed_authority_or_unverified_effects(
    tmp_path, damage
):
    fixture, _ = generated(tmp_path)
    original = fixture.state()
    state = copy.deepcopy(original)
    if damage == "route":
        state["runtime"]["route_group"]["routes"]["slack"]["target_id"] = "other-target"
    elif damage == "credential":
        state["credentials"]["v2"] = "lost"
    elif damage == "pending":
        state["pending"] = []
    elif damage == "registration":
        state["registrations"] += 1
    else:
        state["owner"] = "foreign"
    fixture._write("state", state)
    operation = original["pending"][0]["id"]
    if damage == "owner":
        with pytest.raises(ValueError, match="different fixture"):
            fixture.cleanup({operation: 0})
    else:
        assert fixture.cleanup({operation: 0})["status"] == "blocked"
    assert fixture.directory.exists()
    fixture._write("state", original)
    assert fixture.cleanup({operation: 2})["status"] == "blocked"
    assert fixture.cleanup({operation: 0})["status"] == "cleaned"


def test_existing_ci_runs_generated_recovery_scenarios():
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.load(
        (root / ".github/workflows/tools-platform-ci.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    paths = workflow["on"]["pull_request"]["paths"]
    assert "tests/e2e/tools/atlassian_integration.py" in paths
    assert "tests/e2e/tools/test_atlassian_integration.py" in paths
    assert "tests/e2e/tools/test_release_window.py" in paths
    steps = workflow["jobs"]["plan"]["steps"]
    check = next(
        step for step in steps if step.get("name") == "Test PR planning boundaries"
    )
    assert "tests/e2e/tools/test_atlassian_integration.py" in check["run"]


def test_four_route_fixture_does_not_mutate_shared_release_paths():
    original_paths = tuple(PATHS)
    active = four_route_fixture("active")
    assert tuple(PATHS) == original_paths
    assert "modules/tools/adapters/deploy.py" in active["paths"]
    assert "modules/tools/adapters/deploy.py" not in base_release_fixture()["paths"]


def four_route_candidate():
    candidate = four_route_fixture("active")
    candidate["route_group"]["generation"] = 4
    previous = copy.deepcopy(candidate)
    previous["route_group"].update(status="legacy", generation=2)
    for route in previous["route_group"]["routes"].values():
        route["backend"] = "legacy"
    return previous, candidate


def test_adapter_release_isolation_after_controller_loss_and_group_rollback(tmp_path):
    previous, candidate = four_route_candidate()
    fixture = RecoveryFixture.generate(
        tmp_path,
        previous,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    original = fixture.state()
    expected_adapter_routes = {
        name: {"target_id": name + "-target", "backend": "adapter", "digest": DIGEST}
        for name in CONNECTORS
    }
    expected_effects = {name: 0 for name in CONNECTORS}
    assert original["effects"] == expected_effects
    assert fixture.admits(2)
    for name in CONNECTORS[:2]:
        fixture.interrupt(name, DIGEST)
    restarted = RecoveryFixture(
        fixture.directory,
        previous,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    assert restarted.state()["runtime"]["route_group"]["generation"] == 3
    assert not restarted.admits(2)
    with pytest.raises(ValueError, match="All four prepared routes"):
        restarted.activate(
            candidate,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
    with pytest.raises(ValueError, match="independent runtime readback changed"):
        verify_window(
            candidate,
            restarted.readback,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
    for name in CONNECTORS[2:]:
        restarted.interrupt(name, DIGEST)
    assert restarted.state()["runtime"]["route_group"]["generation"] == 3
    assert (
        restarted.state()["runtime"]["route_group"]["routes"] == expected_adapter_routes
    )
    assert (
        restarted.activate(
            candidate,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
        == 4
    )
    assert (
        restarted.admits(4) and not restarted.admits(2) and not restarted.admits(True)
    )
    assert (
        verify_window(
            candidate,
            restarted.readback,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )["source_revision"]
        == SOURCE
    )
    activated = restarted.state()
    for name in original["runtime"]:
        if name != "route_group":
            assert activated["runtime"][name] == original["runtime"][name]
    for key in ("credentials", "pending", "registrations", "effects"):
        assert activated[key] == original[key]
    with pytest.raises(ValueError, match="new fence"):
        restarted.interrupt("jira", DIGEST)

    assert restarted.fence() == 5
    assert not restarted.admits(4)
    restarted.restore()
    assert restarted.state()["runtime"]["route_group"]["status"] == "fenced"
    assert not restarted.admits(2)
    assert restarted.reopen() == 6
    assert restarted.admits(6) and not restarted.admits(4) and not restarted.admits(2)
    rollback = copy.deepcopy(previous)
    rollback["route_group"]["generation"] = 6
    assert (
        verify_window(
            rollback,
            restarted.readback,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )["source_revision"]
        == SOURCE
    )
    restored = restarted.state()
    assert all(
        route["backend"] == "legacy"
        for route in restored["runtime"]["route_group"]["routes"].values()
    )
    for key in ("credentials", "pending", "registrations", "effects"):
        assert restored[key] == original[key]
    operation = original["pending"][0]["id"]
    assert restarted.cleanup()["status"] == "blocked"
    assert restarted.cleanup({operation: 0})["status"] == "cleaned"
    assert not restarted.directory.exists()


@pytest.mark.parametrize(
    "damage", ("owner", "generation", "route", "component", "pending", "effects")
)
def test_four_route_activation_refuses_changed_generation_or_authority(
    tmp_path, damage
):
    previous, candidate = four_route_candidate()
    fixture = RecoveryFixture.generate(
        tmp_path,
        previous,
        source=SOURCE,
        account=ACCOUNT,
        gateway_image=IMAGE,
        facade_image=IMAGE,
    )
    for name in CONNECTORS:
        fixture.interrupt(name, DIGEST)
    correct = fixture.state()
    tampered = copy.deepcopy(correct)
    if damage == "owner":
        tampered["owner"] = "foreign"
    elif damage == "generation":
        tampered["runtime"]["route_group"]["generation"] = 2
    elif damage == "route":
        tampered["runtime"]["route_group"]["routes"]["github"]["target_id"] = (
            "foreign-target"
        )
    elif damage == "component":
        tampered["runtime"]["gateway"]["image"] = "sha256:" + "e" * 64
    elif damage == "pending":
        tampered["pending"] = []
    else:
        tampered["effects"]["jira"] = 1
    fixture._write("state", tampered)
    with pytest.raises(ValueError):
        fixture.activate(
            candidate,
            source=SOURCE,
            account=ACCOUNT,
            gateway_image=IMAGE,
            facade_image=IMAGE,
        )
    assert fixture.directory.exists()
    fixture._write("state", correct)
    fixture.restore()
    assert fixture.reopen() == 4
    operation = correct["pending"][0]["id"]
    assert fixture.cleanup({operation: 0})["status"] == "cleaned"


def test_cleanup_recovery(tmp_path):
    from tests.e2e.tools.atlassian_fixture_cleanup import JiraFixtureLedger
    from tests.e2e.tools.atlassian_integration import cleanup_recovery
    from tests.e2e.tools.test_atlassian_fixture_cleanup import ProviderFixture

    private = tmp_path / "jira-fixture"
    private.mkdir(mode=0o700)
    inputs = {"tenant_id": "tenant-one", "owner_id": "owner-one", "run_id": "run-one",
              "site_id": "site-one", "project_key": "FIX", "operation_id": "create-one"}
    ledger = JiraFixtureLedger(private / "ledger.json", **inputs)
    reservation = ledger.reserve()
    provider = ProviderFixture()
    provider.add(reservation, "FIX-42")
    provider.add({**reservation, "marker": "unrelated", "owner_id": "someone-else", "run_id": "another-run"},
                 "FOREIGN-1")
    foreign_before = provider.read_issue("FOREIGN-1", site_id="site-one")
    ledger.confirm_created(provider, "FIX-42")
    ledger.track_operation("update-one")
    provider.lose_ack = True
    first = cleanup_recovery(ledger, provider,
                             pending_operations=lambda operation: operation == "update-one",
                             unrelated_issue_id="FOREIGN-1")
    assert first == {"scenario": "SCN-04", "status": "blocked", "cleanup": "pending",
                     "owned_absent": True, "unrelated_unchanged": True}
    assert ledger.state()["cleanup_status"] == "pending"
    assert provider.deletions == ["FIX-42"]
    restarted = JiraFixtureLedger(private / "ledger.json", **inputs)
    pending = cleanup_recovery(restarted, provider,
                               pending_operations=lambda operation: operation == "update-one",
                               unrelated_issue_id="FOREIGN-1")
    assert pending["status"] == "blocked" and pending["owned_absent"] is True
    assert restarted.state()["cleanup_status"] == "pending"
    final = cleanup_recovery(restarted, provider, pending_operations=lambda operation: False,
                             unrelated_issue_id="FOREIGN-1")
    assert final == {"scenario": "SCN-04", "status": "pass", "cleanup": "confirmed",
                     "owned_absent": True, "unrelated_unchanged": True}
    assert provider.read_issue("FIX-42", site_id="site-one") is None
    assert provider.read_issue("FOREIGN-1", site_id="site-one") == foreign_before
    assert provider.deletions == ["FIX-42"]


def test_cleanup_recovery_rejects_foreign_collision_or_incomplete_readback(tmp_path):
    from tests.e2e.tools.atlassian_fixture_cleanup import JiraFixtureLedger
    from tests.e2e.tools.atlassian_integration import cleanup_recovery
    from tests.e2e.tools.test_atlassian_fixture_cleanup import ProviderFixture

    private = tmp_path / "jira-fixture"
    private.mkdir(mode=0o700)
    inputs = {"tenant_id": "tenant-one", "owner_id": "owner-one", "run_id": "run-one",
              "site_id": "site-one", "project_key": "FIX", "operation_id": "create-one"}
    ledger = JiraFixtureLedger(private / "ledger.json", **inputs)
    reservation = ledger.reserve()
    provider = ProviderFixture()
    provider.add({**reservation, "owner_id": "someone-else"}, "COLLISION-1")
    provider.add({**reservation, "marker": "unrelated", "owner_id": "someone-else"}, "FOREIGN-1")
    foreign_before = provider.read_issue("FOREIGN-1", site_id="site-one")
    blocked = cleanup_recovery(ledger, provider, pending_operations=lambda operation: False,
                               unrelated_issue_id="FOREIGN-1")
    assert blocked["status"] == "blocked"
    assert provider.deletions == [] and provider.read_issue("FOREIGN-1", site_id="site-one") == foreign_before
    provider.complete = False
    incomplete = cleanup_recovery(ledger, provider, pending_operations=lambda operation: False,
                                  unrelated_issue_id="FOREIGN-1")
    assert incomplete["status"] == "blocked" and incomplete["owned_absent"] is False
    assert ledger.state()["cleanup_status"] == "pending"


def test_cleanup_recovery_cannot_pass_when_final_provider_readback_fails(tmp_path):
    from tests.e2e.tools.atlassian_fixture_cleanup import JiraFixtureLedger
    from tests.e2e.tools.atlassian_integration import cleanup_recovery
    from tests.e2e.tools.test_atlassian_fixture_cleanup import ProviderFixture

    class OutageProvider(ProviderFixture):
        calls = 0

        def read_issues(self, **kwargs):
            self.calls += 1
            if self.calls == 4:
                raise TimeoutError("final provider readback unavailable")
            return super().read_issues(**kwargs)

    private = tmp_path / "jira-fixture"
    private.mkdir(mode=0o700)
    ledger = JiraFixtureLedger(private / "ledger.json", tenant_id="tenant-one", owner_id="owner-one",
                               run_id="run-one", site_id="site-one", project_key="FIX", operation_id="create-one")
    reservation = ledger.reserve()
    provider = OutageProvider()
    provider.add(reservation, "FIX-42")
    provider.add({**reservation, "marker": "unrelated", "owner_id": "someone-else"}, "FOREIGN-1")
    ledger.confirm_created(provider, "FIX-42")
    result = cleanup_recovery(ledger, provider, pending_operations=lambda operation: False,
                              unrelated_issue_id="FOREIGN-1")
    assert result == {"scenario": "SCN-04", "status": "blocked", "cleanup": "unverified",
                      "owned_absent": False, "unrelated_unchanged": False}
    assert provider.deletions == ["FIX-42"]
    assert cleanup_recovery(ledger, provider, pending_operations=lambda operation: False,
                            unrelated_issue_id="FOREIGN-1")["status"] == "pass"
