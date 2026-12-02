"""Deployment progress reflects completed effects and actual worker liveness."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.provisioning_progress import project_progress

NOW = datetime(2026, 10, 14, 12, tzinfo=UTC)


def projection(
    *,
    next_phases=(),
    journals=(),
    state="running",
    live=True,
    closed=False,
    active=False,
    active_status="Active",
    cluster=None,
):
    workspace = SimpleNamespace(
        status=active_status if active else "Provisioning",
        cluster_id="cluster" if active else None,
        provisioning_operation_id="operation",
    )
    return project_progress(
        workspace=workspace,
        artifacts=[
            {"artifact_metadata_json": json.dumps({"next_phase": phase})}
            for phase in next_phases
        ],
        journals=[{"progress_json": json.dumps(value)} for value in journals],
        operation={
            "state": state,
            "expires_at": (
                None if live is None else NOW + timedelta(seconds=30 if live else -30)
            ),
            "closed_at": NOW - timedelta(seconds=30) if closed else None,
        },
        now=NOW,
        cluster=cluster,
    )


def test_created_cluster_and_failed_bootstrap_retain_completed_steps():
    value = projection(
        next_phases=["apply-infrastructure", "bootstrap-workspace"],
        live=False,
        journals=[
            {
                "phase": "revoked",
                "complete": True,
                "workspace-namespace": {"phase": "grant_intent"},
            }
        ],
    )
    assert value["completed"] == 3
    assert value["total"] == 6
    assert value["current_step"] == "configure"
    assert value["steps"][3]["state"] == "paused"
    assert all(step["state"] == "pending" for step in value["steps"][4:])


def test_expired_execution_is_never_shown_as_running():
    assert projection(live=False)["steps"][1]["state"] == "paused"
    assert projection(live=True)["steps"][1]["state"] == "running"


def test_closed_recovery_with_cleared_expiry_shows_pause_and_completed_infrastructure():
    value = projection(
        next_phases=["apply-infrastructure", "bootstrap-workspace"],
        state="unknown",
        live=None,
        closed=True,
    )
    assert value["completed"] == 3
    assert value["current_step"] == "configure"
    assert value["steps"][3]["state"] == "paused"
    assert value["message"] == (
        "Deployment is paused for recovery. Completed steps are retained."
    )
    assert value["execution_expires_at"] is None
    assert value["current_substep"] is None
    assert all(step["state"] == "pending" for step in value["steps"][4:])


def test_unknown_execution_without_closed_lease_keeps_uncertainty():
    value = projection(state="unknown", live=None)
    assert value["steps"][1]["state"] == "unknown"
    assert "unavailable" in value["message"]


def test_completed_plan_waits_for_next_phase_approval():
    value = projection(next_phases=["apply-infrastructure"], state="succeeded")
    assert value["completed"] == 2
    assert value["steps"][2]["state"] == "waiting"
    assert "approve" in value["message"]


def test_revoked_access_alone_does_not_complete_configuration():
    value = projection(journals=[{"phase": "revoked", "complete": True}])
    assert value["steps"][3]["state"] == "pending"


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_terminal_failure_keeps_remaining_steps_pending(state):
    value = projection(state=state)
    assert value["steps"][1]["state"] == "failed"
    assert value["completed"] == 1


@pytest.mark.parametrize("active_status", ["active", "Active"])
@pytest.mark.parametrize("health_status", ["healthy", "Healthy"])
def test_active_registration_finishes_deployment_steps(active_status, health_status):
    value = projection(
        active=True,
        active_status=active_status,
        state="succeeded",
        cluster=SimpleNamespace(health_status=health_status, last_heartbeat=NOW),
    )
    assert value["completed"] == value["total"] == 6
    assert value["current_step"] is None


@pytest.mark.parametrize("active_status", ["active", "Active"])
@pytest.mark.parametrize("health_status", ["healthy", "Healthy"])
def test_registered_without_fresh_health_does_not_claim_ready(
    active_status, health_status
):
    for cluster in (
        None,
        SimpleNamespace(
            health_status=health_status, last_heartbeat=NOW - timedelta(minutes=6)
        ),
        SimpleNamespace(
            health_status=health_status, last_heartbeat=NOW + timedelta(minutes=6)
        ),
    ):
        value = projection(
            active=True,
            active_status=active_status,
            state="succeeded",
            cluster=cluster,
        )
        assert value["completed"] == 5
        assert value["current_substep"] == "5"
        assert "heartbeat" in value["message"]


@pytest.mark.parametrize("state", ["running", "unknown", "failed", "cancelled"])
def test_canonical_registration_still_requires_successful_operation(state):
    value = projection(
        active=True,
        active_status="active",
        state=state,
        cluster=SimpleNamespace(health_status="healthy", last_heartbeat=NOW),
    )
    assert value["completed"] == 5
    assert value["current_substep"] == "5"


def detailed(*, live=True, current=True, failed=False, extra=()):
    record = {
        "version": 1,
        "started_at": (NOW - timedelta(minutes=3)).isoformat(),
        "updated_at": (NOW - timedelta(seconds=15)).isoformat(),
        "current_stage": "3.2",
        "failed_stage": "3.2" if failed else None,
        "steps": {
            "3.1": {
                "state": "completed",
                "started_at": (NOW - timedelta(minutes=3)).isoformat(),
                "completed_at": (NOW - timedelta(minutes=2)).isoformat(),
                "elapsed_seconds": 60,
            },
            "3.2": {
                "state": "failed" if failed else "running",
                "started_at": (NOW - timedelta(minutes=2)).isoformat(),
                "completed_items": 24,
                "total_items": 29,
                "elapsed_seconds": 105 if failed else None,
            },
        },
        "metrics": {"private": "not a public field"},
    }
    workspace = SimpleNamespace(
        status="Provisioning", cluster_id=None, provisioning_operation_id="operation"
    )
    return project_progress(
        workspace=workspace,
        artifacts=[{"artifact_metadata_json": '{"next_phase":"bootstrap-workspace"}'}],
        journals=[
            *extra,
            {
                "operation_id": "operation",
                "current_claim": current,
                "progress_json": json.dumps(
                    {"phase": "revoked" if failed else "acquiring"}
                ),
                "observation_json": json.dumps(record),
            },
        ],
        operation={
            "state": "running",
            "expires_at": NOW + timedelta(seconds=30 if live else -30),
        },
        now=NOW,
    )


def test_current_substage_shows_actual_counts_and_elapsed_time():
    value = detailed()
    assert value["current_substep"] == "3.2"
    children = value["steps"][3]["substeps"]
    assert [child["state"] for child in children] == [
        "completed",
        "running",
        "pending",
        "pending",
    ]
    assert children[1]["elapsed_seconds"] == 120
    assert children[1]["completed_items"] == 24
    assert children[1]["total_items"] == 29
    assert "private" not in json.dumps(value)


def test_expired_substage_stops_elapsed_clock_and_never_keeps_running():
    value = detailed(live=False)
    child = value["steps"][3]["substeps"][1]
    assert child["state"] == "paused"
    assert child["elapsed_seconds"] == 105


def test_revocation_after_failure_keeps_original_failed_stage():
    value = detailed(failed=True)
    assert value["current_substep"] == "3.2"
    assert value["steps"][3]["state"] == "failed"
    assert value["steps"][3]["substeps"][1]["state"] == "failed"
    assert value["steps"][4]["state"] == "pending"


def test_previous_attempt_is_explicit_and_never_displayed_as_running():
    value = detailed(current=False)
    assert value["bootstrap_attempt"] == "previous"
    assert value["current_substep"] is None
    assert value["steps"][3]["substeps"][1]["state"] == "paused"
    assert value["completed"] == 3


def test_current_claim_wins_over_future_or_foreign_old_observations():
    old = {
        "operation_id": "operation",
        "current_claim": False,
        "observation_json": json.dumps(
            {
                "version": 1,
                "started_at": (NOW + timedelta(hours=1)).isoformat(),
                "steps": {"3.2": {"state": "completed"}},
            }
        ),
    }
    value = detailed(extra=[old, {**old, "operation_id": "foreign"}])
    assert value["current_substep"] == "3.2"
    assert value["steps"][3]["substeps"][1]["completed_items"] == 24
