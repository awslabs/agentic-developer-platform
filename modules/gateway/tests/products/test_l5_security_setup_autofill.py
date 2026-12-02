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


@pytest.mark.parametrize("capability", ["code_review", "vulnerability_remediation"])
@pytest.mark.parametrize("connection_kind", ["installation_id", "credential_id", "managed_gitlab_product_id"])
async def test_repository_source_matches_exact_connection_for_each_supported_binding(capability, connection_kind):
    target = {"record_id": "aws"}
    source = {"record_type": "repository_commit", "record_id": "35", "source_connection_id": "selected-connection", "record_revision": "a" * 40}
    backend = SimpleNamespace(
        options=AsyncMock(
            return_value={
                "capabilities": [capability],
                "connections": [target],
                "regions": ["us-east-1"],
                "unavailable_reasons": [],
                "sources": [source, {**source, "source_connection_id": "other-connection"}, {**source, "record_id": "36"}],
            }
        ),
        current=AsyncMock(side_effect=HTTPException(404)),
    )
    binding = SimpleNamespace(id="selected-repository", native_id="35", installation_id=None, credential_id=None, managed_gitlab_product_id=None)
    binding.provider = "github" if connection_kind == "installation_id" else "gitlab"
    setattr(binding, connection_kind, "selected-connection")
    resolved = {
        "env": (SimpleNamespace(credential_id="aws", namespace="123456789012", native_id="us-east-1"), None),
        "repo": (binding, None),
    }
    selection = SimpleNamespace(environment_binding_id="env", repository_binding_id="repo")
    evidence = await security_evidence(backend, "product", "project", selection, resolved, capability)
    sources = [item["value"] for item in evidence if item["kind"] == "security_source"]
    assert len(sources) == 1
    assert sources[0]["reference"] == source
    assert sources[0]["repository_binding_id"] == "selected-repository"
    assert sources[0]["branch_selection_supported"] is (binding.provider == "github")


async def test_managed_gitlab_option_exposes_the_product_source_identity(test_client, db_session, setup_form):
    form = setup_form
    binding = form.rows[0]
    binding.provider = "gitlab"
    binding.installation_id = None
    binding.managed_gitlab_product_id = form.path.split("/")[3]
    await db_session.commit()
    path = form.path.replace("/devops/", "/security/") + "/code_review"
    response = await test_client.get(path)
    assert response.status_code == 200, response.text
    repository = next(item for item in response.json()["options"] if item["binding_id"] == binding.id)
    assert repository["connection_id"] == binding.managed_gitlab_product_id


def test_registered_revision_source_cannot_recommend_a_moving_branch():
    context, document = packet("code_review")
    context["evidence"][1]["value"]["branch_selection_supported"] = False
    with pytest.raises(ValueError, match="registered revision"):
        validate_document(document, context)
    for key in ("branch", "head_revision"):
        del document["values"][key]
        del document["sources"][key]
    assert validate_document(document, context) == document


async def test_registered_revision_modes_match_only_current_managed_product_sources(db_session, setup_form):
    from src.l5_security_source_modes import registered_revision_sources

    binding = setup_form.rows[0]
    binding.provider = "gitlab"
    binding.installation_id = None
    binding.managed_gitlab_product_id = setup_form.path.split("/")[3]
    await db_session.commit()
    source = {
        "record_type": "repository_commit",
        "record_id": binding.native_id,
        "source_connection_id": binding.managed_gitlab_product_id,
        "record_revision": "a" * 40,
    }
    sources = [source, {**source, "source_connection_id": "another-product"}, {**source, "record_id": "another-repository"}]
    assert await registered_revision_sources(db_session, binding.tenant_id, binding.project_id, sources) == [source]
    binding.status = "revoked"
    await db_session.commit()
    assert await registered_revision_sources(db_session, binding.tenant_id, binding.project_id, sources) == []
