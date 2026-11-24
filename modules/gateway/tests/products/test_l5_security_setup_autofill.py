"""Security reuses the setup persona without inheriting DevOps execution authority."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import validate_document
from sqlalchemy import select

from src.agentauth.task_setup_policy import prepared_tools
from src.l5_setup_security_evidence import security_evidence
from src.l5_setup_task_reads import execute_read
from src.l5_setup_task_scope import prepared_scope
from tests.products.test_l5_setup_autofill import l5_owner, setup_form

__all__ = ["l5_owner", "setup_form"]


def packet(capability="vulnerability_remediation"):
    target = {"connection_id": "aws-connection", "region": "us-east-1"}
    source = {
        "source_id": "source",
        "repository_binding_id": "repo",
        "reference": {"record_type": "document" if capability == "threat_model" else "repository_commit"},
    }
    integration = {"integration_id": "b" * 32, "integration_created_at": "2026-11-24T00:00:00Z", "source_bucket": "example-source-bucket"}
    repo = {"branch": "main", "head_revision": "a" * 40}
    evidence = [
        {"id": key, "kind": kind, "value": value}
        for key, kind, value in (
            ("target", "security_target", target),
            ("source", "security_source", source),
            ("integration", "continuum_integration", integration),
            ("repository", "repository", repo),
        )
    ]
    values = {
        **target,
        "source_id": "source",
        **({} if capability == "threat_model" else repo),
        **(integration if capability == "vulnerability_remediation" else {}),
    }
    sources = {key: next(e["id"] for e in evidence if key in e["value"] and e["value"][key] == value) for key, value in values.items()}
    context = {
        "service_id": "security",
        "capability": capability,
        "context_id": "context",
        "selection": {"repository_binding_id": "repo"},
        "current_values": {},
        "evidence": evidence,
        "discovery": {"version": 3},
    }
    document = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "context",
        "capability": capability,
        "values": values,
        "sources": sources,
        "notes": [],
    }
    return context, document


@pytest.mark.parametrize("capability", ["threat_model", "code_review", "vulnerability_remediation"])
def test_security_values_require_exact_selected_capability_and_evidence(capability):
    context, document = packet(capability)
    assert validate_document(document, context) == document
    for key in document["values"]:
        changed = deepcopy(document)
        changed["values"][key] = "foreign"
        with pytest.raises(ValueError):
            validate_document(changed, context)
    other_service = {**context, "service_id": "devops"}
    with pytest.raises(ValueError):
        validate_document(document, other_service)
    cross_capability = deepcopy(context)
    cross_capability["evidence"][1]["value"]["reference"]["record_type"] = "repository_commit" if capability == "threat_model" else "document"
    with pytest.raises(ValueError):
        validate_document(document, cross_capability)


def test_integration_cannot_mix_sources_and_security_cannot_gain_execution():
    context, document = packet()
    del document["values"]["source_bucket"]
    del document["sources"]["source_bucket"]
    with pytest.raises(ValueError):
        validate_document(document, context)
    assert prepared_tools(context) == {"l5_setup.inspect"}
    assert prepared_tools({**context, "execution": {"mode": "configure_and_test"}}) == set()
    assert prepared_tools({**context, "capability": "investigation"}) == set()


async def test_security_drafts_use_same_persona_and_separate_service_with_native_stops(test_client, db_session, setup_form, monkeypatch):
    form = setup_form
    path = form.path.replace("/devops/", "/security/")
    context, _ = packet()
    monkeypatch.setattr("src.l5_setup_security_evidence.security_evidence", AsyncMock(return_value=context["evidence"][:3]))
    monkeypatch.setattr("src.l5_setup_repository_reader.inspect_repository", AsyncMock(return_value=[context["evidence"][3]]))
    response = await test_client.post(
        path + "/vulnerability_remediation/prepare", json=form.body, headers={"Idempotency-Key": "security-setup-prepare"}
    )
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["request"]["persona"] == "agent-task-gpt-l5-service-setup"
    selected = task["request"]["inputs"]["l5_setup"]
    assert selected["service_id"] == "security" and selected["discovery"]["version"] == 3
    assert "execution" not in selected
    assert (await db_session.scalar(select(SetupDraft))).service_id == "security"
    assert (await test_client.get(form.path + "/vulnerability_remediation")).status_code == 404
    assert (await test_client.get(path + "/investigation")).status_code == 404
    assert (await test_client.get(path + "/penetration_testing")).status_code == 422
    principal = form.caller.principal_id
    monkeypatch.setattr("src.l5_setup_task_scope.require_current_owner", AsyncMock(return_value=("human", principal.removeprefix("human:"))))
    scope = await prepared_scope(
        db_session, tenant=form.caller.tenant_id, principal=principal, submit=task["request"], idempotency_key=task["idempotency_key"]
    )
    for kind in ("deployment", "alarms", "reader"):
        with pytest.raises(HTTPException) as denied:
            await execute_read(scope, {"kind": kind, "target_id": "some-workload"})
        assert denied.value.status_code == 403
    forged = deepcopy(task["request"])
    forged["inputs"]["l5_setup"]["execution"] = {"mode": "configure_and_test"}
    with pytest.raises(HTTPException):
        await prepared_scope(db_session, tenant=form.caller.tenant_id, principal=principal, submit=forged)


async def test_evidence_never_reuses_another_account_integration():
    ref = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "aws",
        "record_id": "aws",
        "record_revision": "1",
        "record_type": "connection",
    }
    backend = SimpleNamespace(
        options=AsyncMock(
            return_value={
                "capabilities": ["vulnerability_remediation"],
                "connections": [ref],
                "sources": [],
                "regions": ["us-east-1"],
                "unavailable_reasons": [],
            }
        ),
        current=AsyncMock(
            return_value=(
                None,
                SimpleNamespace(
                    revision=1,
                    hash="hash",
                    settings={"connection_ref": {**ref, "record_id": "other"}, "region": "us-east-1", "continuum": {"invalid": "must-not-read"}},
                ),
            )
        ),
    )
    selection = SimpleNamespace(environment_binding_id="env", repository_binding_id=None)
    resolved = {"env": (SimpleNamespace(credential_id="aws", namespace="123456789012", native_id="us-east-1"), None)}
    evidence = await security_evidence(backend, "product", "project", selection, resolved, "vulnerability_remediation")
    assert not any(e["kind"] == "continuum_integration" for e in evidence)
    assert evidence[-1]["value"]["same_target"] is False
    assert evidence[-1]["value"]["provider_contacted"] is False
