"""Candidate authority remains separate and shares sealed finite job checks."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re

import pytest

from l5_services.adapters.transform.provider_job import NDJSON_BINARY_SHA256, finite_provider_job
from l5_services.adapters.transform.qualification_candidate import ACTION, candidate_job, digest


def test_maximum_admitted_candidate_fits_deployed_invocation_and_existing_setup_lease():
    from l5_services.adapters.transform.qualification_candidate import (
        CANDIDATE_SETTLEMENT_SECONDS, CandidateSelection, remaining_candidate_seconds,
    )
    from l5_services.workers.bindings import SETUP_LEASE_SECONDS

    _, _, request = case()
    selection = CandidateSelection.model_validate(request["selection"])
    now = datetime.fromisoformat(request["deadline_at"]) - timedelta(seconds=selection.deadline_seconds)
    lease_until = now + timedelta(seconds=SETUP_LEASE_SECONDS)
    # Read the deployment's actual timeout input; the Terraform mock suite also
    # verifies Lambda uses it and SQS visibility is at least six times longer.
    budgets = Path(__file__).resolve().parents[2] / "infra/modules/worker-runtime/budgets.tf"
    deployed_timeout = int(re.search(r"transform_worker_timeout_seconds\s*=\s*(\d+)", budgets.read_text()).group(1))
    assert selection.deadline_seconds == 240
    assert remaining_candidate_seconds(request, lease_until, now) == selection.deadline_seconds
    assert selection.deadline_seconds + CANDIDATE_SETTLEMENT_SECONDS < min(deployed_timeout, SETUP_LEASE_SECONDS)
    with pytest.raises(ValueError):
        CandidateSelection.model_validate({**request["selection"], "deadline_seconds": selection.deadline_seconds + 1})


def test_candidate_queue_delay_and_short_lease_never_replenish_the_original_budget():
    from l5_services.adapters.transform.qualification_candidate import remaining_candidate_seconds

    _, _, request = case()
    deadline = datetime.fromisoformat(request["deadline_at"])
    start = deadline - timedelta(seconds=240)
    lease_until = start + timedelta(seconds=300)
    assert remaining_candidate_seconds(request, lease_until, start + timedelta(seconds=120)) == 120
    assert remaining_candidate_seconds(request, start + timedelta(seconds=170), start) == 140
    with pytest.raises(TimeoutError):
        remaining_candidate_seconds(request, lease_until, deadline)
    with pytest.raises(TimeoutError):
        remaining_candidate_seconds(request, start + timedelta(seconds=30), start)


def case():
    scope = {"tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a"}
    reference = {
        "tenant_id": "tenant-a",
        "project_id": "project-a",
        "source_connection_id": "connection-a",
        "record_type": "connection",
        "record_id": "connection-a",
        "record_revision": "revision-a",
    }
    source = {**reference, "record_type": "repository_commit", "record_id": "repository-a", "record_revision": "a" * 40}
    settings = {
        "connection_ref": reference,
        "executor_binding_ref": {**reference, "record_type": "executor_binding"},
        "test_policy_ref": {**reference, "record_type": "test_policy"},
        "definition_ref": {
            **reference,
            "record_type": "transform_definition",
            "record_id": "AWS/python-version-upgrade",
        },
        "read_paths": ["src"],
        "write_paths": ["src/app.py"],
        "excluded_paths": [".git"],
        "region": "us-east-1",
        "goal_defaults": {"kind": "refactor", "summary": "Simplify the parser"},
    }
    selected = {
        "purpose": ACTION,
        "operation_id": "operation-a",
        "scope": scope,
        "qualified": False,
        "selection": {
            "configuration_revision": 2,
            "source_ref": source,
            "agent_minutes": 1,
            "deadline_seconds": 240,
            "max_cost": "1",
        },
        "pins": {
            "provider_image": "registry/provider@sha256:" + "b" * 64,
            "check_image": "registry/check@sha256:" + "c" * 64,
            "node_name": "node-a",
            "node_uid": "d" * 36,
            "isolation_sha256": "e" * 64,
        },
        "transform_settings": settings,
        "deadline_at": (datetime.now(UTC) + timedelta(minutes=4)).isoformat(),
    }
    manifest = {"scope": scope, "run_id": "operation-a", "sources": [source], "source_snapshot_ids": ["snapshot-a"]}
    intent = {
        **scope,
        "run_id": "operation-a",
        "executor_name": "tf-" + "a" * 40,
        "attempt_token": "a" * 64,
        "input_hash": digest(manifest),
        "image_digest": "sha256:" + "b" * 64,
        "binary_sha256": NDJSON_BINARY_SHA256,
        "definition_revision": "revision-a",
        "goal": settings["goal_defaults"],
        **{
            key: settings[key]
            for key in ("definition_ref", "executor_binding_ref", "read_paths", "write_paths", "excluded_paths")
        },
    }
    return intent, manifest, selected


def test_explicit_candidate_uses_exact_definition_finite_budget_and_tool_mediator():
    intent, manifest, selected = case()
    job = candidate_job(intent, manifest, selected)
    assert job["argv"] == ["/usr/local/bin/atx", "json"] and job["active_deadline_seconds"] == 240
    assert job["session_request"]["params"]["trustAllTools"] is False
    assert job["session_request"]["params"]["agentMinutesLimit"] == "1"
    assert job["session_request"]["params"]["transformationName"] == "AWS/python-version-upgrade"
    assert "qualified" not in job and "credentials" not in job


@pytest.mark.parametrize(
    "change",
    [
        "scope",
        "source",
        "definition",
        "image",
        "paths",
        "goal",
        "manifest",
        "expired",
        "unbounded",
        "ready",
        "purpose",
        "token",
    ],
)
def test_candidate_cannot_change_scope_or_reuse_normal_ready_flags(change):
    intent, manifest, selected = deepcopy(case())
    if change == "scope":
        selected["scope"]["product_id"] = "foreign"
        manifest["scope"] = {**manifest["scope"], "product_id": "product-a"}
    elif change == "source":
        selected["selection"]["source_ref"] = {**selected["selection"]["source_ref"], "record_revision": "b" * 40}
    elif change == "definition":
        intent["definition_ref"] = {**intent["definition_ref"], "record_id": "foreign"}
    elif change == "image":
        intent["image_digest"] = "sha256:" + "f" * 64
    elif change == "paths":
        intent["write_paths"] = ["outside"]
    elif change == "goal":
        intent["goal"] = {"kind": "refactor", "summary": "Different work"}
    elif change == "manifest":
        manifest["source_snapshot_ids"] = ["another"]
    elif change == "expired":
        selected["deadline_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif change == "unbounded":
        selected["selection"]["agent_minutes"] = 10
    elif change == "ready":
        selected["qualified"] = True
    elif change == "purpose":
        selected["purpose"] = "submit"
    else:
        intent["attempt_token"] = "invalid"
    with pytest.raises((PermissionError, ValueError)):
        candidate_job(intent, manifest, selected)


def test_candidate_authorization_cannot_be_used_as_normal_qualification():
    intent, manifest, selected = case()
    with pytest.raises(ValueError):
        finite_provider_job(intent, manifest, selected, selected["selection"])
