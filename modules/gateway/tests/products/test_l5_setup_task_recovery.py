"""Continue only the proven, stopped configuration phase without replaying discovery."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import ConfigurationReceipt
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import digest, task_request
from sqlalchemy import select

from src import l5_setup_task_recovery as recovery
from src.agentauth.task_tool_policy import codex_tool_name
from src.l5_integration import GatewayConfigurationBackend
from src.tasks.records import payload_digest
from tests.products.test_l5_devops_setup_activation import api_setup, l5_owner
from tests.products.test_l5_setup_autofill import setup_form

__all__ = ["api_setup", "l5_owner", "setup_form"]


@pytest.mark.parametrize("changed", [None, "source", "journal", "revision"])
async def test_preview_rechecks_native_snapshot_before_returning(changed, monkeypatch):
    draft = SimpleNamespace(tenant_id="tenant", task={"request": {}}, revision=1)
    proof = {"source_digest": "original", "draft_task_sha256": digest(draft.task), "draft_revision": 1}
    backend = SimpleNamespace(actor=SimpleNamespace(org_id="tenant"), db=SimpleNamespace(scalar=AsyncMock(return_value=draft)))
    monkeypatch.setattr(recovery, "owner", AsyncMock(return_value=(SimpleNamespace(id="owner"), None, None)))
    monkeypatch.setattr(recovery, "setup_caller", AsyncMock(return_value=SimpleNamespace(tenant_id="tenant", principal_id="human:owner")))
    monkeypatch.setattr(recovery, "task_status", AsyncMock(return_value={"task_id": "task", "status": "failed"}))
    monkeypatch.setattr(recovery, "get_store", lambda: SimpleNamespace(repository=None))
    monkeypatch.setattr(recovery, "inspect_recovery", AsyncMock(return_value={"allowed": True, "proof": {"setup_reconciliation": proof}}))

    async def final_scope(*args, **kwargs):
        if changed == "journal":
            draft.task["changed"] = True
        if changed == "revision":
            draft.revision += 1
        return SimpleNamespace(current_source_digest="changed" if changed == "source" else "original")

    monkeypatch.setattr(recovery, "prepared_scope", final_scope)
    if changed:
        with pytest.raises(HTTPException) as error:
            await recovery.preview(None, backend, "product", "project")
        assert error.value.detail["code"] == "setup_continuation_changed"
    else:
        assert (await recovery.preview(None, backend, "product", "project"))[-1]["prior_task_id"] == "task"


def execution_tool(document):
    arguments = json.dumps({"action": "run", "document": document}, separators=(",", ":"), sort_keys=True)
    binding = {
        "tool": "l5_setup.execute",
        "call_id": "call_one",
        "turn_id": "turn",
        "arguments_json": arguments,
        "invocation_id": "invocation",
        "generation": 1,
        "runtime_attempt_id": "attempt",
    }
    return (
        {**binding, "operation_status": "unknown", "content": None, "automatic_replay_permitted": False, "request_digest": payload_digest(binding)},
        {
            "turn_id": "turn",
            "responses_response": {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_one",
                        "namespace": "mcp__adp",
                        "name": codex_tool_name("l5_setup.execute"),
                        "arguments": arguments,
                    }
                ]
            },
        },
    )


async def test_native_no_edit_proof_requires_exact_plan_identity_and_absent_commit(api_setup, db_session, l5_owner, monkeypatch):
    setup = api_setup
    backend = GatewayConfigurationBackend(db_session, l5_owner)
    configuration, version = await backend.store.current(setup.fixture.product_id, setup.fixture.project_id, "devops")
    # This fixture tests recovery of the ordinary saved configuration. Binding
    # source/ownership revalidation has its own shared prepared-scope tests.
    values = {"binding_id": "binding", "workload_kind": "ecs", "resource_arn": "service", "telemetry_arn": "logs", "reader_mode": "managed"}
    document = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "context",
        "capability": "investigation",
        "values": {**values, "alarm_arns": ["alarm"]},
        "sources": {**dict.fromkeys(values, "target"), "alarm_arns": "alarm-evidence"},
        "notes": [],
    }
    context = {
        "context_id": "context",
        "capability": "investigation",
        "current_values": {},
        "product_id": configuration.product_id,
        "project_id": configuration.project_id,
        "evidence": [
            {"id": "target", "kind": "investigation_target", "value": values},
            {
                "id": "alarm-evidence",
                "kind": "workload_alarms",
                "value": {"resource_arn": "service", "complete": True, "alarms": [{"alarm_arn": "alarm"}]},
            },
        ],
        "execution": {
            "mode": "configure_and_test",
            "configuration_id": configuration.configuration_id,
            "configuration_revision": version.revision,
            "configuration_hash": version.hash,
            "binding_id": "binding",
        },
    }
    original = {
        "request": task_request(context, "Continue the selected setup"),
        "principal_id": "human:" + l5_owner.user_id,
        "execution": {
            "phase": "configuring",
            "effects": {},
            "configuration_revision": version.revision,
            "configuration_hash": version.hash,
            "plan": {"document": document, "alarm_arn": "alarm"},
        },
    }
    draft = SetupDraft(
        tenant_id=setup.tenant,
        draft_id="draft",
        product_id=configuration.product_id,
        project_id=configuration.project_id,
        owner_id=l5_owner.user_id,
        service_id="devops",
        capability="investigation",
        revision=3,
        values={},
        selection={},
        task=deepcopy(original),
    )
    db_session.add(draft)
    await db_session.commit()
    scope = SimpleNamespace(db=db_session, draft=draft, context=context, current_source_digest="c" * 64)
    prepared = AsyncMock(return_value=scope)
    monkeypatch.setattr(recovery, "prepared_scope", prepared)
    tool, model = execution_tool(document)
    evidence = {
        "task": {
            "input_payload": original["request"],
            "persona": "agent-task-gpt-l5-service-setup",
            "tool_grants": ["l5_setup.inspect", "l5_setup.execute"],
        },
        "unresolved_setup": [tool],
        "models": [model],
    }
    proof = await recovery.native_configuration_proof(backend, draft, evidence)
    assert proof["configuration_effect"] == "not_committed" and proof["tool_output_available"] is False
    assert draft.task == original and tool["operation_status"] == "unknown"
    for patch in (
        {"effects": {"configuration": {"revision": 2}}},
        {"effects": None},
        {"phase": "testing"},
        {"stopped": True},
        {"lease": {"id": "active"}},
        {"lease": {"id": "10000000-0000-4000-8000-000000000001", "expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()}},
        {"lease": {"id": "10000000-0000-4000-8000-000000000001", "expires_at": "2020-01-01T00:00:00"}},
        {"plan": {"document": document, "alarm_arn": None}},
    ):
        draft.task = {**deepcopy(original), "execution": {**deepcopy(original["execution"]), **patch}}
        await db_session.commit()
        with pytest.raises(HTTPException):
            await recovery.native_configuration_proof(backend, draft, evidence)
    draft.task = deepcopy(original)
    await db_session.commit()
    expired = {"id": "10000000-0000-4000-8000-000000000001", "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
    draft.task = {**deepcopy(original), "execution": {**deepcopy(original["execution"]), "lease": expired}}
    await db_session.commit()
    proof = await recovery.native_configuration_proof(backend, draft, evidence)
    assert proof["expired_execution_lease"] == expired
    assert draft.task["execution"]["lease"] == expired  # preview is read-only
    for field, value in (
        ("operation_status", "pending"),
        ("content", "invented"),
        ("request_digest", "wrong"),
        ("arguments_json", json.dumps({"action": "run", "document": {}})),
        ("automatic_replay_permitted", True),
    ):
        changed = deepcopy(evidence)
        changed["unresolved_setup"][0][field] = value
        with pytest.raises(HTTPException):
            await recovery.native_configuration_proof(backend, draft, changed)
    db_session.add(
        ConfigurationReceipt(
            tenant_id=setup.tenant,
            product_id=configuration.product_id,
            project_id=configuration.project_id,
            service_id="devops",
            principal_id=l5_owner.user_id,
            operation="edit",
            idempotency_key="setup-config-context",
            request_hash="a" * 64,
            configuration_id=configuration.configuration_id,
            revision=version.revision,
        )
    )
    await db_session.commit()
    with pytest.raises(HTTPException) as committed:
        await recovery.native_configuration_proof(backend, draft, evidence)
    assert committed.value.detail["code"] == "setup_configuration_outcome_unconfirmed"
    prepared.side_effect = HTTPException(403, detail={"code": "owner_revoked"})
    with pytest.raises(HTTPException) as revoked:
        await recovery.native_configuration_proof(backend, draft, evidence)
    assert revoked.value.detail["code"] == "owner_revoked"


@pytest.mark.parametrize(
    "expired_lease,report_only,expired_reader", [(False, False, False), (True, False, False), (False, True, False), (False, False, True)]
)
async def test_public_continuation_preserves_journal_and_uses_new_idempotent_task(
    test_client, db_session, setup_form, monkeypatch, expired_lease, report_only, expired_reader
):
    form = setup_form
    # Public preparation, followed by a simulated stopped host journal. Native
    # recovery proof is tested above and Task/accounting fences in agentauth.
    monkeypatch.setattr("src.l5_setup_incident_evidence.incident_evidence", AsyncMock(return_value=[]))
    body = {**form.body, "selection": {"environment_binding_id": "env"}}
    result = await test_client.post(form.path + "/investigation/prepare", json=body, headers={"Idempotency-Key": "prepare_before_failure"})
    assert result.status_code == 200, result.text
    draft = await db_session.scalar(select(SetupDraft))
    old = deepcopy(draft.task)
    context = old["request"]["inputs"]["l5_setup"]
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    context["execution"] = {
        "mode": "configure_and_test",
        "expires_at": expires,
        "configuration_id": "config",
        "configuration_hash": "a" * 64,
        "configuration_revision": 1,
    }
    document = {"context_id": context["context_id"], "values": {}, "sources": {"investigation_guidance": "reader-proof"}}
    old["execution"] = {"phase": "configuring", "effects": {}, "plan": {"document": document, "alarm_arn": "alarm"}}
    if report_only:
        old["execution"].update(phase="ready", effects={"configuration": {"revision": 2}}, run_id="completed-run")
    if expired_lease:
        old["execution"]["lease"] = {
            "id": "10000000-0000-4000-8000-000000000001",
            "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        }
    if expired_reader:
        old["execution"] = {"phase": "discovering", "effects": {}, "error": {"code": "setup_reader_verification_required", "retryable": False}}
    expected_execution = deepcopy(old["execution"])
    if expired_reader:
        expected_execution.pop("error")
    expected_execution.pop("lease", None)
    old["inspections"] = [
        {"query": {"kind": "reader"}, "evidence": [{"id": "reader-proof", "kind": "reader_capabilities", "value": {"verified": True}}]}
    ]
    if expired_reader:
        old["inspections"].extend(
            {
                "query": {"kind": "repository_file", "path": f"file-{i}.tf"},
                "evidence": [{"id": f"page-{i}", "kind": "repository_file", "value": {"content": "x" * 4000}}],
            }
            for i in range(20)
        )
    draft.task = deepcopy(old)
    await db_session.commit()
    task_id = "tsk_10000000-0000-4000-8000-000000000001"
    receipt = {"prior_task_id": task_id, "snapshot": "b" * 64, "proof": {"setup_reconciliation": {"configuration_effect": "not_committed"}}}
    if expired_lease:
        receipt["proof"]["setup_reconciliation"]["expired_execution_lease"] = deepcopy(old["execution"]["lease"])

    if expired_reader:
        receipt["proof"]["setup_reconciliation"].update(contract="l5-setup-expired-reader-before-plan-v1", document=document)

    async def preview(request, backend, product_id, project_id):
        member, product, project = await recovery.owner(backend, product_id, project_id, "devops", "investigation")
        selected = await backend.db.scalar(recovery.query(backend, product_id, project_id, member.id, "investigation"))
        scope = SimpleNamespace(context=deepcopy(context), current_source_digest=context["discovery"]["source_digest"], profile_revision=1)
        return selected, scope, product, project, receipt

    monkeypatch.setattr(recovery, "preview", preview)
    monkeypatch.setattr(recovery, "prepare_execution", AsyncMock(return_value=deepcopy(context["execution"])))
    payload = {
        "prior_task_id": task_id,
        "expected_revision": draft.revision,
        "snapshot": receipt["snapshot"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat() if report_only else expires,
        "reason": "Continue after the backend fix",
    }
    path = form.path + "/investigation/continue"
    headers = {"Idempotency-Key": "continue_saved_setup_01"}
    stale = await test_client.post(path, json={**payload, "snapshot": "c" * 64}, headers=headers)
    assert stale.status_code == 412, stale.text
    continued = await test_client.post(path, json=payload, headers=headers)
    assert continued.status_code == 200, continued.text
    new = continued.json()["task"]
    assert new["status"] == "prepared" and new["task_id"] is None
    assert new["idempotency_key"] != old["idempotency_key"]
    assert new["request"]["inputs"]["l5_setup"]["context_id"] == context["context_id"]
    assert new["request"]["inputs"]["l5_setup"]["continuation"]["document"] == document
    if report_only:
        recovery.prepare_execution.assert_not_awaited()
        assert new["request"]["inputs"]["l5_setup"]["execution"]["expires_at"] == expires
        assert new["request"]["inputs"]["l5_setup"]["continuation"]["phase"] == "ready"
    assert new["execution"] == expected_execution
    assert new["discovery_evidence"] == [e for r in old["inspections"] for e in r["evidence"]]
    prepared_context = new["request"]["inputs"]["l5_setup"]
    assert any(e["id"] == "reader-proof" for e in prepared_context["evidence"])
    assert not any(e["id"].startswith("page-") for e in prepared_context["evidence"])
    assert len(prepared_context["continuation"]["completed_reads"]) == len(old["inspections"])
    assert new["previous_task_ids"] == [task_id]
    replay = await test_client.post(path, json=payload, headers=headers)
    assert replay.status_code == 200 and replay.json() == continued.json()
    conflict = await test_client.post(path, json={**payload, "reason": "different"}, headers=headers)
    assert conflict.status_code == 409
    await db_session.refresh(draft)
    assert draft.task["continuations"][0]["previous"] == old
    assert draft.task["execution"] == expected_execution


async def test_prepare_does_not_discard_failed_configuration_journal(test_client, db_session, setup_form, monkeypatch):
    form = setup_form
    response = await test_client.post(
        form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_for_recovery_guard"}
    )
    assert response.status_code == 200
    draft = await db_session.scalar(select(SetupDraft))
    draft.task = {**draft.task, "execution": {"phase": "configuring", "effects": {}}}
    await db_session.commit()
    monkeypatch.setattr("src.l5_setup_autofill.task_status", AsyncMock(return_value={"status": "failed"}))
    rejected = await test_client.post(
        form.path + "/release_readiness/prepare", json={**form.body, "expected_revision": 1}, headers={"Idempotency-Key": "do_not_reset_failed_setup"}
    )
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "setup_execution_continuation_required"
    await db_session.refresh(draft)
    assert draft.revision == 1 and draft.task["execution"]["phase"] == "configuring"
