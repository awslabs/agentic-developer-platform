"""Product-scoped editable release drafts and durable ordinary Task handoff."""

import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import validate_document, values_for
from sqlalchemy import func, select

from src import l5_setup_autofill as routes
from src.l5_setup_evidence import bounded, file_evidence
from src.products.models import ProductSourceBinding
from src.shared.models.vault import ChannelTenantMap
from src.tasks.authz import Caller
from src.tasks.records import payload_digest
from tests.products.test_i05 import REQUEST
from tests.products.test_l5_configuration_host import l5_owner as l5_owner

__all__ = ["l5_owner"]


@pytest.fixture
async def setup_form(test_client, test_engine, db_session, l5_owner, monkeypatch):
    async with test_engine.begin() as conn:
        await conn.run_sync(L5Base.metadata.create_all)
    response = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "setup_autofill_product"})
    assert response.status_code == 201, response.text
    ids = response.json()
    connection = ChannelTenantMap(
        id="setup-connection", org_id=l5_owner.org_id, provider="github", provider_scope_id="27", installation_id="17", ownership_disputed=False
    )
    db_session.add(connection)
    await db_session.flush()
    rows = []
    for identity, kind, provider, native, desired in [
        ("repo", "repository", "github", "35", {}),
        ("env", "environment", "aws", "us-east-1", {}),
        ("pipeline", "pipeline", "github", "11", {"repository_id": "35"}),
        ("other-pipeline", "pipeline", "github", "12", {"repository_id": "36"}),
    ]:
        rows.append(
            ProductSourceBinding(
                tenant_id=l5_owner.org_id,
                project_id=ids["project_id"],
                id=identity,
                kind=kind,
                provider=provider,
                namespace="27" if provider == "github" else "123456789012",
                native_id=native,
                desired=desired,
                installation_id=connection.id,
            )
        )
    db_session.add_all(rows)
    await db_session.commit()
    monkeypatch.setattr(routes, "connection_access", AsyncMock(return_value=connection))
    evidence = AsyncMock(return_value=[{"id": "repository", "kind": "repository", "value": {"branch": "main", "head_revision": "a" * 40}}])
    monkeypatch.setattr("src.l5_setup_evidence.repository_evidence", evidence)
    caller = Caller("human:" + l5_owner.user_id, l5_owner.org_id, frozenset({"adp-tasks/read", "adp-tasks/submit"}))
    monkeypatch.setattr("src.tasks.routes.caller_for", AsyncMock(return_value=caller))
    store = Mock()
    store.repository._read_idempotency.return_value = None
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: store)
    return SimpleNamespace(
        path=f"/v1/products/{ids['product_id']}/projects/{ids['project_id']}/services/devops/setup-drafts",
        caller=caller,
        store=store,
        evidence=evidence,
        rows=rows,
        body={"expected_revision": 0, "selection": {"repository_binding_id": "repo", "environment_binding_id": "env"}, "values": {}},
    )


async def test_separate_capability_drafts_cas_and_no_native_configuration(test_client, db_session, setup_form):
    form = setup_form
    for capability in ["release_readiness", "release_verification"]:
        response = await test_client.put(form.path + "/" + capability, json={**form.body, "values": {"branch": capability}})
        assert response.status_code == 200, response.text
        assert response.json()["runtime_ready"] is False
        assert response.json()["revision"] == 1
    stale = await test_client.put(form.path + "/release_readiness", json=form.body)
    assert stale.status_code == 412
    assert (await test_client.get(form.path + "/release_readiness")).json()["values"] == {"branch": "release_readiness"}
    assert await db_session.scalar(select(func.count()).select_from(SetupDraft)) == 2
    assert await db_session.scalar(select(func.count()).select_from(Configuration)) == 0
    form.evidence.assert_not_awaited()


async def test_prepared_request_replay_and_accepted_task_reconnect(test_client, setup_form):
    form = setup_form
    response = await test_client.post(form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_prepare_test_1"})
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["status"] == "prepared"
    context = task["request"]["inputs"]["l5_setup"]
    assert [v["binding_id"] for v in context["evidence"][0]["value"]["pipelines"]] == ["pipeline"]
    assert task["request"]["persona"] == "agent-task-gpt-l5-service-setup"
    replay = await test_client.post(form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_prepare_test_1"})
    assert replay.status_code == 200
    assert replay.json()["task"] == task
    assert form.evidence.await_count == 1
    form.store.repository._read_idempotency.return_value = {"request_digest": payload_digest(task["request"]), "task_id": "task-one"}
    form.store.load_task.return_value = SimpleNamespace(
        task_id="task-one",
        status="running",
        tenant_id=form.caller.tenant_id,
        owner_principal_id=form.caller.principal_id,
        persona="agent-task-gpt-l5-service-setup",
    )
    read = await test_client.get(form.path + "/release_readiness")
    assert read.status_code == 200, read.text
    assert read.json()["task"]["task_id"] == "task-one"
    duplicate = await test_client.post(
        form.path + "/release_readiness/prepare", json={**form.body, "expected_revision": 1}, headers={"Idempotency-Key": "setup_prepare_test_2"}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "setup_task_in_progress"


async def test_source_changes_during_reads_and_invalid_values_do_not_persist(test_client, db_session, setup_form):
    form = setup_form
    invalid = await test_client.post(
        form.path + "/release_readiness/prepare",
        json={**form.body, "values": {"target_url": "https://example.test"}},
        headers={"Idempotency-Key": "setup_prepare_invalid"},
    )
    assert invalid.status_code == 422

    async def mutate(*args):
        form.rows[0].revision += 1
        await db_session.commit()
        return []

    form.evidence.side_effect = mutate
    changed = await test_client.post(form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_prepare_changed"})
    assert changed.status_code == 412, changed.text
    assert changed.json()["detail"]["code"] == "setup_sources_changed"
    assert await db_session.scalar(select(func.count()).select_from(SetupDraft)) == 0


async def test_foreign_selection_product_and_task_cannot_be_read(test_client, setup_form):
    form = setup_form
    result = await test_client.put(
        form.path + "/release_readiness", json={**form.body, "selection": {**form.body["selection"], "repository_binding_id": "foreign"}}
    )
    assert result.status_code == 422
    assert (await test_client.get(form.path.replace("/v1/products/", "/v1/products/foreign-") + "/release_readiness")).status_code == 404
    first = await test_client.post(form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_prepare_foreign"})
    assert first.status_code == 200
    form.store.repository._read_idempotency.return_value = {"request_digest": payload_digest(first.json()["task"]["request"]), "task_id": "foreign"}
    form.store.load_task.return_value = SimpleNamespace(tenant_id="other", owner_principal_id=form.caller.principal_id)
    assert (await test_client.get(form.path + "/release_readiness")).status_code == 404


async def test_task_outage_does_not_lose_successful_draft_save(test_client, setup_form, monkeypatch):
    form = setup_form
    first = await test_client.post(form.path + "/release_readiness/prepare", json=form.body, headers={"Idempotency-Key": "setup_prepare_outage"})
    assert first.status_code == 200
    monkeypatch.setattr("src.tasks.routes.get_store", Mock(side_effect=HTTPException(503)))
    saved = await test_client.put(form.path + "/release_readiness", json={**form.body, "expected_revision": 1, "values": {"branch": "release"}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["values"] == {"branch": "release"}
    assert saved.json()["task"]["status"] == "unavailable"


@pytest.mark.parametrize(
    "values",
    [
        {"unknown": "x"},
        {"head_revision": "main"},
        {"target_url": "https://u:p@example.test"},
        {"scenario_paths": ["../secret"]},
        {"base_revision": "a" * 40, "head_revision": "a" * 40},
    ],
)
def test_typed_values_reject_invalid_setup(values):
    with pytest.raises(ValueError):
        values_for("release_verification" if "target_url" in values or "scenario_paths" in values else "release_readiness", values)


def test_repository_bytes_verified_and_coverage_honest():
    data = b'{"scripts":{"test":"vitest"}}'
    sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    blob = {"encoding": "base64", "size": len(data), "content": base64.b64encode(data).decode(), "sha": sha}
    result = file_evidence("package.json", blob, "a" * 40)
    assert result["value"]["content"] == data.decode()
    with pytest.raises(ValueError):
        file_evidence("package.json", {**blob, "sha": "b" * 40}, "a" * 40)
    assert bounded([result])[-1]["value"]["complete"] is False


def test_output_context_and_evidence_ids_are_required():
    ctx = {
        "context_id": "context",
        "capability": "release_readiness",
        "evidence": [{"id": "repository", "kind": "repository", "value": {"branch": "main", "head_revision": "a" * 40}}],
    }
    doc = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "context",
        "capability": "release_readiness",
        "values": {"branch": "main"},
        "sources": {"branch": "repository"},
        "notes": [],
    }
    assert validate_document(doc, ctx)["values"] == {"branch": "main"}
    for invalid in [{**doc, "context_id": "other"}, {**doc, "sources": {"branch": "invented"}}, {**doc, "ready": True}]:
        with pytest.raises(ValueError):
            validate_document(invalid, ctx)


@pytest.mark.parametrize("execute", [False, True])
async def test_incident_task_uses_environment_without_repository_and_reconnects(test_client, setup_form, monkeypatch, execute):
    form = setup_form
    incident = AsyncMock(return_value=[{"id": "saved_workload", "kind": "investigation_target", "value": {"binding_id": "space"}}])
    monkeypatch.setattr("src.l5_setup_incident_evidence.incident_evidence", incident)
    body = {**form.body, "selection": {"environment_binding_id": "env"}}
    if execute:
        body["execution"] = {"mode": "configure_and_test", "expires_at": "2030-01-01T02:00:00Z"}

        async def authorize(backend, product, project, capability, request, evidence):
            return {**request.model_dump(mode="json"), "configuration_hash": "a" * 64, "configuration_revision": 1}

        monkeypatch.setattr("src.l5_setup_execution_contract.prepare_execution", authorize)
    path = form.path + "/investigation"
    response = await test_client.post(path + "/prepare", json=body, headers={"Idempotency-Key": "incident_setup_prepare_01"})
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["request"]["inputs"]["l5_setup"]["capability"] == "investigation"
    if execute:
        assert task["request"]["inputs"]["l5_setup"]["execution"]["expires_at"] == body["execution"]["expires_at"]
        assert task["execution"]["phase"] == "discovering"
    assert task["request"]["inputs"]["l5_setup"]["selection"] == {
        "environment_binding_id": "env",
        "repository_binding_id": None,
        "repository_branch": None,
    }
    form.evidence.assert_not_awaited()
    incident.assert_awaited_once()
    replay = await test_client.post(path + "/prepare", json=body, headers={"Idempotency-Key": "incident_setup_prepare_01"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["task"] == task
    assert incident.await_count == 1
    if execute:
        conflict = await test_client.post(
            path + "/prepare",
            json={**body, "execution": {**body["execution"], "expires_at": "2030-01-01T03:00:00Z"}},
            headers={"Idempotency-Key": "incident_setup_prepare_01"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "idempotency_conflict"
    wrong = await test_client.put(
        path, json={**form.body, "expected_revision": 1, "selection": {"environment_binding_id": "env", "repository_binding_id": "foreign"}}
    )
    assert wrong.status_code == 422
    assert (await test_client.get(path)).json()["task"] == task


@pytest.mark.parametrize("source_changed", [False, True])
async def test_incident_refreshes_expired_sources_before_repository_read(test_client, db_session, setup_form, monkeypatch, source_changed):
    form = setup_form

    async def connection_access(*args):
        return await db_session.get(ChannelTenantMap, "setup-connection", populate_existing=True)

    async def incident(*args, **kwargs):
        if source_changed:
            form.rows[0].revision += 1
            await db_session.flush()
        # The real incident collector expires ORM state after live AWS reads.
        db_session.expire_all()
        return []

    async def repository(binding, connection, query):
        assert (binding.provider, binding.native_id, connection.id) == ("github", "35", "setup-connection")
        return [{"id": "repository", "kind": "repository", "value": {"branch": "main", "head_revision": "a" * 40}}]

    reader = AsyncMock(side_effect=repository)
    monkeypatch.setattr(routes, "connection_access", connection_access)
    monkeypatch.setattr("src.l5_setup_incident_evidence.incident_evidence", incident)
    monkeypatch.setattr("src.l5_setup_repository_reader.inspect_repository", reader)
    response = await test_client.post(form.path + "/investigation/prepare", json=form.body, headers={"Idempotency-Key": "incident_expired_sources"})
    if source_changed:
        assert response.status_code == 412, response.text
        assert response.json()["detail"]["code"] == "setup_sources_changed"
        reader.assert_not_awaited()
        assert await db_session.scalar(select(func.count()).select_from(SetupDraft)) == 0
    else:
        assert response.status_code == 200, response.text
        reader.assert_awaited_once()
        context = response.json()["task"]["request"]["inputs"]["l5_setup"]
        assert context["evidence"][-1]["value"]["head_revision"] == "a" * 40
        assert context["discovery"]["version"] == 2
        assert context["discovery"]["max_reads"] == 32
    assert await db_session.scalar(select(func.count()).select_from(Configuration)) == 0


def test_incident_output_cannot_mix_workloads_or_invent_access():
    first = {"binding_id": "space", "workload_kind": "ecs", "resource_arn": "service-one", "telemetry_arn": "logs-one", "reader_mode": "managed"}
    second = {**first, "resource_arn": "service-two", "telemetry_arn": "logs-two"}
    ctx = {
        "context_id": "context",
        "capability": "investigation",
        "evidence": [
            {"id": "one", "kind": "investigation_target", "value": first},
            {"id": "two", "kind": "investigation_target", "value": second},
        ],
    }
    doc = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "context",
        "capability": "investigation",
        "values": first,
        "sources": dict.fromkeys(first, "one"),
        "notes": [],
    }
    assert validate_document(doc, ctx)["values"] == first
    for invalid in [{**first, "telemetry_arn": "logs-two"}, {**first, "role_arn": "invented"}, {**first, "workload_kind": "eks"}]:
        with pytest.raises(ValueError):
            validate_document({**doc, "values": invalid, "sources": dict.fromkeys(invalid, "one")}, ctx)
