"""The exact operation selector grants only the existing bounded recovery path."""

from dataclasses import replace
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from harness_jobs.execution_descriptors import ExecutionStep, encode_execution_steps
from harness_jobs.identity import decode_payload, encode_payload, payload_digest
from pydantic import ValidationError

from app.adapters import bootstrap_observer as observer
from app.routers.lifecycle_observation import LifecycleObservation, ObserveLifecycle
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


CONTINUATION = {
    "predecessor_invocation_id": "domain-" + "a" * 32,
    "expected_workload_uid": "d0390e08-7cc4-42c2-a6ac-9d0b53a31c68",
    "expected_credential_epoch": 1,
    "audit_id": "24b873d7-d9c2-4ff8-8abf-b7810ff346db",
    "audit_at": "2026-11-12T04:50:06.746900Z",
}
UNBOUND_CONTINUATION = {
    "kind": "expired-unbound",
    "predecessor_invocation_id": CONTINUATION["predecessor_invocation_id"],
    "expected_credential_epoch": 1,
}


async def test_management_http_lifecycle_observation_keeps_native_gates(
    client, monkeypatch
):
    import uuid
    from types import SimpleNamespace

    from superplane_auth.policy import Permission

    from app.config import settings
    from app.models.workspace import Workspace
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.routers import lifecycle_observation
    from tests.conftest import async_session_test
    from tests.test_organization_grants import seed

    org, _, headers = await seed(monkeypatch)
    workspace, operation = uuid.uuid4(), uuid.uuid4()
    async with async_session_test() as db:
        db.add(
            Workspace(
                id=workspace,
                org_id=org,
                name="stopped-lifecycle",
                isolation_mode="dedicated",
                status="Provisioning",
            )
        )
        await db.flush()
        db.add(
            WorkspaceGrantRecord(
                workspace_id=workspace,
                org_id=org,
                principal="verified-human",
                principal_type="human",
                permissions=Permission.PROVISION.value,
            )
        )
        await db.commit()
    dispatcher, row, _ = lifecycle_source(monkeypatch, "bootstrap-workspace")
    row.update(
        org_id=str(org),
        workspace_id=str(workspace),
        operation_id=str(operation),
        requester="verified-human",
    )
    original = deepcopy(row)
    original_post = dispatcher.transport.post.side_effect

    async def post(route, body):
        result = await original_post(route, body)
        return {**result, "continuation": continuation_receipt(result["not_after"])}

    dispatcher.transport.post.side_effect = post
    composition = SimpleNamespace(
        operation_connect=dispatcher.connect, dispatcher=dispatcher
    )
    monkeypatch.setattr(lifecycle_observation, "_composition", lambda _: composition)
    monkeypatch.setattr(
        lifecycle_observation, "async_session_factory", async_session_test
    )
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    path = f"/workspaces/{workspace}/lifecycle-recovery/{operation}/observe"
    body = {
        "expected_version": 6,
        "expected_fence": 11,
        "observation_continuation": UNBOUND_CONTINUATION,
    }
    assert (await client.post(path, json=body)).status_code == 401
    foreign = path.replace(str(workspace), str(uuid.uuid4()))
    assert (await client.post(foreign, headers=headers, json=body)).status_code == 403
    dispatcher.transport.post.assert_not_awaited()
    response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["observation_only"] is True
    assert response.json()["selector"]["operation_id"] == str(operation)
    route, published = dispatcher.transport.post.await_args.args
    assert route == "/dispatch" and published["mode"] == "recovery"
    assert published["observation_continuation"] == UNBOUND_CONTINUATION
    assert row == original
    assert dispatcher.enabled is False
    assert settings.superplane_operation_dispatch_enabled is False
    dispatcher.transport.post.reset_mock()
    assert (
        await client.post(path, headers=headers, json={**body, "expected_fence": 10})
    ).status_code == 403
    row["requester"] = "another-human"
    assert (await client.post(path, headers=headers, json=body)).status_code == 403
    row["requester"] = original["requester"]
    dispatcher.enabled = True
    assert (await client.post(path, headers=headers, json=body)).status_code == 403
    dispatcher.enabled = False
    for suffix, request_body in (
        ("resume", {"reauthorization_id": str(uuid.uuid4())}),
        (
            "decision",
            {"reauthorization_id": str(uuid.uuid4()), "result": "allowed-once"},
        ),
    ):
        assert (
            await client.post(
                f"/workspaces/{workspace}/bootstrap-recovery/{suffix}",
                headers=headers,
                json=request_body,
            )
        ).status_code == 503
    assert (
        await client.post(
            path.removesuffix("observe") + "cancel-unstarted-preparation",
            headers=headers,
            json={"expected_version": 6, "expected_fence": 11},
        )
    ).status_code == 503
    dispatcher.transport.post.assert_not_awaited()


def continuation_receipt(not_after):
    return {
        "predecessor_invocation_id": CONTINUATION["predecessor_invocation_id"],
        "receipt_id": "b" * 64,
        "predecessor_envelope_digest": "c" * 64,
        "authority_reference_id": "paid-domain-observation:" + "b" * 64,
        "max_runtime_seconds": 300,
        "issued_at": (
            datetime.fromisoformat(not_after) - timedelta(seconds=300)
        ).isoformat(),
    }


@pytest.mark.parametrize("continuation", [CONTINUATION, UNBOUND_CONTINUATION])
async def test_exact_continuation_is_forwarded_and_protected_receipt_checked(
    monkeypatch,
    continuation,
):
    dispatcher, row, _ = lifecycle_source(monkeypatch)
    original_post = dispatcher.transport.post.side_effect

    async def post(route, body):
        result = await original_post(route, body)
        return {**result, "continuation": continuation_receipt(result["not_after"])}

    dispatcher.transport.post.side_effect = post
    request = ObserveLifecycle(
        expected_version=6, expected_fence=11, observation_continuation=continuation
    )
    body = request.model_dump(mode="json", exclude_none=True)
    result = await observer.publish_lifecycle(dispatcher, row, **body)
    assert (
        dispatcher.transport.post.await_args.args[1]["observation_continuation"]
        == continuation
    )
    assert (
        result["continuation"]["predecessor_invocation_id"]
        == CONTINUATION["predecessor_invocation_id"]
    )
    assert result["invocation_id"] != CONTINUATION["predecessor_invocation_id"]
    assert result["observation_only"] is True


@pytest.mark.parametrize(
    "change",
    [
        {"expected_workload_uid": CONTINUATION["expected_workload_uid"]},
        {"audit_id": CONTINUATION["audit_id"]},
        {"audit_at": CONTINUATION["audit_at"]},
        {"expected_credential_epoch": 2},
        {"expected_credential_epoch": True},
        {"kind": "renew"},
        {"kind": None},
        {"not_after": "2099-01-01T00:00:00Z"},
    ],
)
def test_unbound_continuation_has_no_workload_attestation_or_authority_override(change):
    with pytest.raises(ValidationError):
        ObserveLifecycle(
            expected_version=4,
            expected_fence=8,
            observation_continuation={**UNBOUND_CONTINUATION, **change},
        )


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "predecessor",
        "invocation",
        "receipt",
        "digest",
        "authority",
        "runtime",
        "deadline",
    ],
)
async def test_mismatched_continuation_response_requires_outcome_observation(
    monkeypatch, change
):
    dispatcher, row, _ = lifecycle_source(monkeypatch)
    original_post = dispatcher.transport.post.side_effect

    async def post(route, body):
        result = await original_post(route, body)
        receipt = continuation_receipt(result["not_after"])
        result["continuation"] = receipt
        if change == "absent":
            del result["continuation"]
        elif change == "predecessor":
            receipt["predecessor_invocation_id"] = "domain-" + "d" * 32
        elif change == "invocation":
            result.update(
                invocation_id=receipt["predecessor_invocation_id"],
                principal=receipt["predecessor_invocation_id"] + "#1",
            )
        elif change == "receipt":
            receipt["receipt_id"] = "invalid"
        elif change == "digest":
            receipt["predecessor_envelope_digest"] = "invalid"
        elif change == "authority":
            receipt["authority_reference_id"] = "old-authority"
        elif change == "runtime":
            receipt["max_runtime_seconds"] = 3601
        else:
            receipt["issued_at"] = result["not_after"]
        return result

    dispatcher.transport.post.side_effect = post
    with pytest.raises(RuntimeError, match="observe the original"):
        await observer.publish_lifecycle(
            dispatcher,
            row,
            expected_version=6,
            expected_fence=11,
            observation_continuation=CONTINUATION,
        )
    dispatcher.transport.post.assert_awaited_once()


@pytest.mark.parametrize("change", ["epoch", "override", "uid", "audit", "predecessor"])
def test_continuation_request_cannot_carry_mutable_authority(change):
    request = deepcopy(CONTINUATION)
    if change == "epoch":
        request["expected_credential_epoch"] = True
    elif change == "override":
        request["not_after"] = "2099-01-01T00:00:00Z"
    elif change == "uid":
        request["expected_workload_uid"] = "any-pod"
    elif change == "audit":
        request["audit_id"] = "caller-observed-exit"
    else:
        request["predecessor_invocation_id"] = "unbound"
    with pytest.raises(ValidationError):
        ObserveLifecycle(
            expected_version=1, expected_fence=1, observation_continuation=request
        )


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
