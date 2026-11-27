"""Agent-selected source/deployment reads stay bound to the prepared Product."""

import base64
import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from src import l5_setup_task_reads as routes
from src.l5_setup_repository_reader import file_window, safe_path
from src.l5_setup_task_scope import SetupReadOwner, prepared_scope
from tests.products.test_l5_setup_autofill import l5_owner, setup_form

__all__ = ["l5_owner", "setup_form"]


def test_repository_windows_verify_full_blob_and_do_not_split_unicode():
    raw = ("a" * 3999 + "é" + "end").encode()
    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    blob = {"size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode(), "sha": sha}
    first = file_window("infra/main.tf", blob, "a" * 40, 0)
    second = file_window("infra/main.tf", blob, "a" * 40, first["next_offset"])
    assert first["content"] + second["content"] == raw.decode()
    assert second["next_offset"] is None
    with pytest.raises(ValueError):
        file_window("infra/main.tf", {**blob, "sha": "b" * 40}, "a" * 40, 0)
    for path in ("../outside", "/root/file", ".git/config", "a/../b", ".env", "state.tfstate", "private.key"):
        with pytest.raises(ValueError):
            safe_path(path)


def test_task_read_owner_is_not_a_human_login_and_query_has_no_write_path():
    owner = SetupReadOwner("tenant", "user")
    assert owner.auth_source != "jwt"
    assert owner.token_use != "access"
    assert owner.is_admin is False
    for query in (
        {"kind": "apply"},
        {"kind": "repository_file", "path": "../secret"},
        {"kind": "deployment", "target_id": "saved", "account_id": "other"},
    ):
        with pytest.raises(ValueError):
            routes.Inspection.model_validate(query)


async def prepare(test_client, form, monkeypatch):
    monkeypatch.setattr("src.l5_setup_incident_evidence.incident_evidence", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "src.l5_setup_repository_reader.inspect_repository",
        AsyncMock(return_value=[{"id": "repository", "kind": "repository", "value": {"head_revision": "a" * 40, "branch": "main"}}]),
    )
    body = {**form.body, "selection": {**form.body["selection"], "repository_branch": "main"}}
    response = await test_client.post(form.path + "/investigation/prepare", json=body, headers={"Idempotency-Key": "setup_research_prepare"})
    assert response.status_code == 200, response.text
    return response.json()["task"]


async def test_prepared_scope_rejects_changed_owner_request_and_sources(test_client, db_session, setup_form, monkeypatch):
    form = setup_form
    task = await prepare(test_client, form, monkeypatch)
    principal = form.caller.principal_id
    monkeypatch.setattr("src.l5_setup_task_scope.require_current_owner", AsyncMock(return_value=("human", principal.removeprefix("human:"))))
    selected = await prepared_scope(
        db_session, tenant=form.caller.tenant_id, principal=principal, submit=task["request"], idempotency_key=task["idempotency_key"]
    )
    assert selected.context["selection"]["repository_branch"] == "main"
    assert selected.backend.actor.auth_source == "prepared_setup_task"
    forged = deepcopy(task["request"])
    forged["instructions"] = "different request"
    with pytest.raises(HTTPException):
        await prepared_scope(db_session, tenant=form.caller.tenant_id, principal=principal, submit=forged)
    with pytest.raises(HTTPException):
        await prepared_scope(db_session, tenant=form.caller.tenant_id, principal=principal, submit=task["request"], idempotency_key="wrong")
    form.rows[0].revision += 1
    await db_session.commit()
    with pytest.raises(HTTPException) as error:
        await prepared_scope(db_session, tenant=form.caller.tenant_id, principal=principal, submit=task["request"])
    assert error.value.detail["code"] == "setup_sources_changed"


async def test_owner_continuation_proves_original_sources_unchanged_after_unselected_additions(test_client, db_session, setup_form, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from src.products.models import ProductSourceBinding

    form = setup_form
    task = await prepare(test_client, form, monkeypatch)
    principal = form.caller.principal_id
    monkeypatch.setattr("src.l5_setup_task_scope.require_current_owner", AsyncMock(return_value=("human", principal.removeprefix("human:"))))
    arguments = {"tenant": form.caller.tenant_id, "principal": principal, "submit": task["request"]}
    original = await prepared_scope(db_session, **arguments)
    row = form.rows[0]
    added = ProductSourceBinding(
        tenant_id=row.tenant_id,
        project_id=row.project_id,
        id="unselected-addition",
        kind="repository",
        provider="github",
        namespace=row.namespace,
        native_id="new-repo",
        desired={},
        installation_id=row.installation_id,
        created_at=datetime.now(UTC),
    )
    db_session.add(added)
    await db_session.commit()
    with pytest.raises(HTTPException) as ordinary:
        await prepared_scope(db_session, **arguments)
    assert ordinary.value.detail["code"] == "setup_sources_changed"
    continued = await prepared_scope(db_session, **arguments, allow_source_additions=True)
    assert continued.current_source_digest != original.current_source_digest
    assert continued.context == original.context
    # Editing any original source (even an unselected one), removing it, or
    # falsely treating a preexisting binding as an addition cannot pass the hash.
    for target, field, value in (
        (row, "revision", row.revision + 1),
        (form.rows[3], "status", "revoked"),
        (added, "created_at", datetime.now(UTC) - timedelta(days=1)),
    ):
        before = getattr(target, field)
        setattr(target, field, value)
        await db_session.commit()
        with pytest.raises(HTTPException) as changed:
            await prepared_scope(db_session, **arguments, allow_source_additions=True)
        assert changed.value.detail["code"] == "setup_sources_changed"
        setattr(target, field, before)
        await db_session.commit()


async def test_inspection_persists_replayable_evidence_without_configuration_write(test_client, db_session, setup_form, monkeypatch):
    form = setup_form
    task = await prepare(test_client, form, monkeypatch)
    principal = form.caller.principal_id
    monkeypatch.setattr("src.l5_setup_task_scope.require_current_owner", AsyncMock(return_value=("human", principal.removeprefix("human:"))))
    identity = SimpleNamespace(task_id="tsk_" + str(uuid4()), tenant=form.caller.tenant_id, canonical_principal=principal)
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=identity))
    monkeypatch.setattr(routes, "require_body_attempt", Mock())
    monkeypatch.setattr(routes, "get_task_agent_runtime", Mock())
    monkeypatch.setattr(routes, "task_runtime", Mock(return_value=SimpleNamespace(repository=Mock())))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", Mock())
    monkeypatch.setattr(routes, "authorize_tool", Mock(return_value={"task": {"input_payload": task["request"]}}))
    read = AsyncMock(return_value=[{"id": "deployment", "kind": "deployment", "value": {"exists": True}}])
    monkeypatch.setattr(routes, "execute_read", read)
    body = routes.ReadBody.model_construct(
        schema_version="1.0",
        attempt=None,
        operation_id=str(uuid4()),
        operation="inspect",
        payload=routes.Inspection(kind="deployment", target_id="saved_workload"),
    )
    for candidate in (
        {"kind": "investigation_target", "target_id": "saved_workload"},
        {"kind": "apply", "target_id": "saved_workload"},
        {"kind": "repository_file", "path": "../secret"},
        {"kind": "deployment", "target_id": "saved_workload", "path": "infra/main.tf"},
    ):
        body.payload = routes.InspectionCandidate(**candidate)
        rejected = await routes.inspect_setup(body, Mock(), db_session)
        validation = rejected["evidence"][0]
        assert validation["kind"] == "setup_inspection_validation"
        assert validation["value"]["valid"] is False
        assert validation["value"]["reads_performed"] is False
        assert validation["value"]["changes_made"] is False
        assert "deployment" in validation["value"]["allowed_kinds"]
        assert "apply" not in validation["value"]["allowed_kinds"]
        assert read.await_count == 0
    public = (await test_client.get(form.path + "/investigation")).json()
    assert public["task"]["discovery_evidence"] == []
    assert public["revision"] == 1
    body.payload = routes.InspectionCandidate(kind="deployment", target_id="saved_workload")
    first = await routes.inspect_setup(body, Mock(), db_session)
    assert first["evidence"][0]["value"] == {"exists": True}
    assert await routes.inspect_setup(body, Mock(), db_session) == first
    assert read.await_count == 1
    body.payload = routes.Inspection(kind="alarms", target_id="saved_workload")
    with pytest.raises(HTTPException) as error:
        await routes.inspect_setup(body, Mock(), db_session)
    assert error.value.status_code == 409
    public = (await test_client.get(form.path + "/investigation")).json()
    assert public["task"]["discovery_evidence"] == first["evidence"]
    assert public["revision"] == 1
    body.payload = routes.InspectionCandidate(kind="investigation_target", target_id="saved_workload")
    monkeypatch.setattr(routes, "authorize_tool", Mock(side_effect=HTTPException(403, "Native authority revoked")))
    with pytest.raises(HTTPException) as denied:
        await routes.inspect_setup(body, Mock(), db_session)
    assert denied.value.status_code == 403
    assert read.await_count == 1


async def test_deployment_permission_failure_is_not_absence(monkeypatch):
    from src import l5_setup_deployment_reader as reader

    native = Mock()
    native.get_function.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"RequestId": "request"}}, "GetFunction"
    )
    provider = Mock()
    provider.client.return_value = native
    service = Mock(
        selected_binding=AsyncMock(return_value=SimpleNamespace(provider_identity={"account_id": "123456789012", "region": "us-east-1"})),
        selected_provider=AsyncMock(return_value=provider),
    )
    monkeypatch.setattr(reader, "SetupDevopsReader", lambda scope: service)
    scope = SimpleNamespace(
        context={
            "evidence": [
                {
                    "id": "saved",
                    "kind": "investigation_target",
                    "value": {"workload_kind": "lambda", "resource_arn": "arn:aws:lambda:us-east-1:123456789012:function:example"},
                }
            ]
        }
    )
    result = await reader.inspect_deployment(scope, {"kind": "deployment", "target_id": "saved"})
    assert result[0]["kind"] == "access_gap"
    assert result[0]["value"]["provider_code"] == "AccessDeniedException"
    assert "exists" not in result[0]["value"]
    with pytest.raises(HTTPException):
        await reader.inspect_deployment(scope, {"kind": "deployment", "target_id": "foreign"})
