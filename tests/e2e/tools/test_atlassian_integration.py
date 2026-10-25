"""Isolated release-recovery scenarios; these are not deployed acceptance."""

import copy
from pathlib import Path

import pytest
import yaml

from modules.tools.scripts.reconcile_release import reconcile
from modules.tools.scripts.release_scope import operator_sequence
from modules.tools.scripts.release_window import verify_window
from tests.e2e.tools.atlassian_integration import RecoveryFixture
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
