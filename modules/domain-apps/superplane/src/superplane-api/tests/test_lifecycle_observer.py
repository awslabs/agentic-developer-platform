"""The exact operation selector grants only the existing bounded recovery path."""

from dataclasses import replace
from copy import deepcopy

import pytest
from harness_jobs.execution_descriptors import ExecutionStep, encode_execution_steps
from harness_jobs.identity import decode_payload, encode_payload, payload_digest
from pydantic import ValidationError

from app.adapters import bootstrap_observer as observer
from app.routers.lifecycle_observation import LifecycleObservation
from app.services.operation_approvals import ApprovalDenied
from tests.test_bootstrap_observer import setup


def lifecycle_source(monkeypatch, phase="prepare-partial-apply"):
    dispatcher, row, lease = setup(monkeypatch)
    dispatcher._domain_registration.return_value.update(
        status="Provisioning", cluster_id=None
    )
    request = decode_payload(row["request_payload"])
    request = replace(
        request,
        parameters={
            "lifecycle_phase": phase,
            "runtime_config_sha256": "a" * 64,
            "execution_steps": encode_execution_steps(
                [ExecutionStep(phase, "superplane-lifecycle", phase, "b" * 64)]
            ),
        },
    )
    row.update(
        action="provision",
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
    )
    return dispatcher, row, lease


@pytest.mark.parametrize("phase", sorted(observer.LIFECYCLE_PHASES))
async def test_supported_lifecycle_uses_exact_existing_recovery_dispatch(
    monkeypatch, phase
):
    dispatcher, row, _ = lifecycle_source(monkeypatch, phase)
    result = await observer.publish_lifecycle(
        dispatcher, row, expected_version=6, expected_fence=11
    )
    dispatcher.transport.post.assert_awaited_once_with(
        "/dispatch",
        {
            "domain": "superplane",
            "mode": "recovery",
            **{k: row[k] for k in observer.FIELDS},
            "expected_version": 6,
            "expected_fence": 11,
        },
    )
    dispatcher._registration.assert_awaited_once_with(row)
    assert result["selector"] == {k: row[k] for k in observer.FIELDS}
    assert result["observation_only"] is True


@pytest.mark.parametrize("phase", ["apply-infrastructure", "prepare-partial-apply"])
async def test_original_bootstrap_publisher_does_not_expand_to_other_phases(
    monkeypatch, phase
):
    dispatcher, row, _ = lifecycle_source(monkeypatch, phase)
    with pytest.raises(ApprovalDenied):
        await observer.publish(dispatcher, row, expected_version=6, expected_fence=11)
    dispatcher.transport.post.assert_not_awaited()


@pytest.mark.parametrize("change", ["action", "active_workspace", "registered_cluster"])
async def test_changed_original_action_or_workspace_phase_refuses(monkeypatch, change):
    dispatcher, row, _ = lifecycle_source(monkeypatch, "apply-infrastructure")
    original = deepcopy(row)
    if change == "action":
        row["action"] = "teardown"
    elif change == "active_workspace":
        dispatcher._domain_registration.return_value["status"] = "Active"
    else:
        dispatcher._domain_registration.return_value["cluster_id"] = "completed-cluster"
    with pytest.raises(ApprovalDenied):
        await observer.publish_lifecycle(
            dispatcher, original, expected_version=6, expected_fence=11
        )
    dispatcher.transport.post.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        "phase",
        "descriptor",
        "multiple_steps",
        "missing_runtime",
        "controller",
        "digest",
        "action",
    ],
)
async def test_non_lifecycle_or_changed_admission_cannot_publish(monkeypatch, change):
    dispatcher, row, _ = lifecycle_source(monkeypatch)
    request = decode_payload(row["request_payload"])
    parameters = dict(request.parameters)
    if change == "phase":
        parameters["lifecycle_phase"] = "prepare-infrastructure"
    elif change == "descriptor":
        parameters["execution_steps"] = encode_execution_steps(
            [
                ExecutionStep(
                    "apply-infrastructure",
                    "superplane-lifecycle",
                    "apply-infrastructure",
                    "b" * 64,
                )
            ]
        )
    elif change == "multiple_steps":
        parameters["execution_steps"] = encode_execution_steps(
            [
                ExecutionStep(
                    "prepare-partial-apply",
                    "superplane-lifecycle",
                    "prepare-partial-apply",
                    "b" * 64,
                ),
                ExecutionStep(
                    "apply-infrastructure",
                    "superplane-lifecycle",
                    "apply-infrastructure",
                    "b" * 64,
                ),
            ]
        )
    elif change == "missing_runtime":
        parameters.pop("runtime_config_sha256")
    elif change == "controller":
        parameters["controller_deployment_id"] = "foreign-controller"
    elif change == "action":
        request = replace(request, action="teardown")
        row["action"] = "teardown"
    request = replace(request, parameters=parameters)
    row["request_payload"] = encode_payload(request)
    row["plan_digest"] = "0" * 64 if change == "digest" else payload_digest(request)
    with pytest.raises(ApprovalDenied):
        await observer.publish_lifecycle(
            dispatcher, row, expected_version=6, expected_fence=11
        )
    dispatcher.transport.post.assert_not_awaited()


@pytest.mark.parametrize("field", ["expected_version", "expected_fence"])
@pytest.mark.parametrize("value", [True, "1", 1.0, 0, -1, None])
def test_observation_requires_exact_positive_integer_version_and_fence(field, value):
    with pytest.raises(ValidationError):
        LifecycleObservation(
            **{**dict(expected_version=1, expected_fence=1), field: value}
        )


@pytest.mark.parametrize(
    "extra", ["operation_id", "mode", "parameters", "retry", "cancel", "enabled"]
)
def test_observation_cannot_supply_authority_or_execution_overrides(extra):
    with pytest.raises(ValidationError):
        LifecycleObservation(
            expected_version=1, expected_fence=1, **{extra: "override"}
        )
