"""Post-setup reads follow only the Task's own completed binding generation."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.api.bindings import _intent_hash
from l5_services.devops.resource_scope import ResourceSelection
from l5_services.models.setup import BindingOperation, SetupIntent

from src.l5_setup_task_scope import SetupDevopsReader


@pytest.mark.parametrize(
    "change",
    [
        None,
        "another_generation",
        "suspended",
        "unfinished",
        "consent_open",
        "foreign_owner",
        "foreign_operation",
        "different_selection",
        "intent_changed",
        "operation_failed",
        "wrong_association",
        "wrong_native_space",
        "no_intent",
    ],
)
async def test_reader_accepts_own_completed_generation_and_rejects_other_changes(change):
    selection = {
        "account_id": "123456789012",
        "region": "us-east-1",
        "workload_kind": "lambda",
        "resource_arn": "arn:aws:lambda:us-east-1:123456789012:function:demo",
        "telemetry_arn": "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/demo:*",
        "role_arn": "arn:aws:iam::123456789012:role/reader",
        "setup_role_arn": "arn:aws:iam::123456789012:role/setup",
        "connection_ref": {
            "tenant_id": "tenant",
            "project_id": "project",
            "source_connection_id": "connection",
            "record_id": "connection",
            "record_revision": "v1",
            "record_type": "credential",
        },
    }
    selected = {
        "mode": "configure_access",
        "binding_id": "binding",
        "binding_generation": 1,
        "configuration_id": "config",
        "configuration_revision": 1,
        "resource_selection": selection,
    }
    saved = {"binding_id": "binding", "binding_generation": 1, "native_space_id": "space"}
    journal = {"phase": "ready", "effects": {"consent_closed": True, "resource_verification": {"operation_id": "operation"}}}
    binding = SimpleNamespace(
        tenant_id="tenant",
        binding_id="binding",
        configuration_id="config",
        generation=2,
        scope={"owner_id": "owner"},
        state="ready",
        native_resource_ref={"record_id": "space"},
    )
    intent = SetupIntent(
        tenant_id="tenant",
        operation_id="operation",
        product_id="product",
        project_id="project",
        service_id="devops",
        actor_id="owner",
        idempotency_key="setup-access-context",
        configuration_id="config",
        scope=binding.scope,
        request={"action": "check", "configuration_revision": 1, "binding_id": "binding", "resource_selection": deepcopy(selection)},
        binding_generation=2,
        authorization={"purpose": "devops_resource_verification"},
        intent_hash="",
    )
    intent.intent_hash = _intent_hash(intent)
    operation = BindingOperation(
        tenant_id="tenant",
        operation_id="operation",
        binding_id="binding",
        action="check",
        state="succeeded",
        revision=2,
        gaps=[],
        readback_ref={
            "kind": "devops_resource_verification",
            "association_journal": {
                "state": "observed",
                "attempt_id": "operation",
                "native_space_id": "space",
                "scope_fingerprint": ResourceSelection(**selection).fingerprint(),
            },
        },
    )
    if change == "another_generation":
        binding.generation += 1
    if change == "suspended":
        binding.state = "suspended"
    if change == "unfinished":
        journal["phase"] = "verifying"
    if change == "consent_open":
        journal["effects"]["consent_closed"] = False
    if change == "foreign_owner":
        intent.actor_id = "someone_else"
    if change == "foreign_operation":
        intent.idempotency_key = "another_operation"
    if change == "different_selection":
        intent.request["resource_selection"]["role_arn"] += "-other"
    if change == "intent_changed":
        intent.authorization["purpose"] = "different"
    if change == "operation_failed":
        operation.state = "blocked"
    if change == "wrong_association":
        operation.readback_ref["association_journal"]["attempt_id"] = "other"
    if change == "wrong_native_space":
        binding.native_resource_ref["record_id"] = "other"
    rows = {SetupIntent: None if change == "no_intent" else intent, BindingOperation: operation}
    db = SimpleNamespace(get=AsyncMock(side_effect=lambda model, key, **kwargs: rows[model]))
    scope = SimpleNamespace(
        owner_id="owner",
        backend=SimpleNamespace(db=db),
        draft=SimpleNamespace(task={"execution": journal}),
        context={
            "product_id": "product",
            "project_id": "project",
            "context_id": "context",
            "execution": selected,
            "evidence": [{"id": "incident_setup", "value": saved}],
        },
    )
    reader = SetupDevopsReader(scope)
    reader.current = AsyncMock(return_value=(object(), object()))
    reader.binding = AsyncMock(return_value=binding)
    if change is None:
        assert await reader.selected_binding() is binding
    else:
        with pytest.raises(HTTPException) as rejected:
            await reader.selected_binding()
        assert rejected.value.detail == {"code": "setup_configuration_changed"}
    # A normal unchanged binding needs no exception or native-operation read.
    binding.generation, binding.state = 1, "ready"
    db.get.reset_mock()
    assert await reader.selected_binding() is binding
    db.get.assert_not_awaited()
