"""A code scan can follow its selected branch without inheriting repair authority."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.continuum_target import branch_selection, target_detail
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.run_input import RunInput

from src.auth import l5_continuum_branch_scope as branch
from src.l5_service_identity import worker_id
from src.products.models import ProductOperation, Project
from src.products.source_routes import source_ref_authorized


@pytest.fixture
def selected(monkeypatch):
    original = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "connection",
        "record_type": "repository_commit",
        "record_id": "123",
        "record_revision": "a" * 40,
    }
    selector = {**original, "record_type": "repository_branch", "record_revision": "release/stable"}
    settings = {
        "capabilities": ["code_review", "vulnerability_remediation"],
        "source_refs": [original],
        "code_review_branch_selector": selector,
        "continuum_branch_selector": {**selector, "record_revision": "main"},
    }
    target = {
        "target_id": "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb",
        "capability": "code_review",
        "selector": selector,
        "original_source_ref": original,
        "source_ref": {**original, "record_revision": "b" * 40},
        "source_binding_id": "source",
        "source_binding_generation": 7,
        "configuration_id": "configuration",
        "configuration_revision": 4,
        "configuration_hash": "c" * 64,
        "binding_id": "security-binding",
        "parent_delegation_id": "parent",
        "idempotency_key": "code-branch-target-001",
        "owner_id": "owner",
        "repair_enrollment": None,
    }
    job = SimpleNamespace(
        id=target["target_id"],
        operation=branch.OPERATION,
        state="succeeded",
        actor_id="owner",
        product_id="product",
        project_id="project",
        binding_id="source",
        binding_generation=7,
        request={key: target[key] for key in ("capability", "configuration_revision", "binding_id", "idempotency_key")},
        receipt=target,
    )
    job.request_hash = branch.target_digest(job.request)
    job.key_hash = branch.target_digest(["tenant", "product", "project", "owner", target["idempotency_key"]])
    config = SimpleNamespace(product_id="product", project_id="project", service_id="security", owner_id="owner", handoff_state="linked")
    version = SimpleNamespace(hash=target["configuration_hash"], settings=settings)
    project = SimpleNamespace(archived_at=None, configuration={"basic": {"repositories": [original]}})
    binding = SimpleNamespace(
        id="source",
        generation=7,
        status="healthy",
        kind="repository",
        provider="github",
        tenant_id="tenant",
        project_id="project",
        installation_id="connection",
        native_id="123",
        observed={"source_revision": original["record_revision"]},
        desired={},
        unlinked_at=None,
    )
    models = {ProductOperation: job, Configuration: config, ConfigurationVersion: version, Project: project}
    db = SimpleNamespace(get=AsyncMock(side_effect=lambda model, key, **kwargs: models[model]))
    monkeypatch.setattr("src.products.l5_branch_sources.owned_repository_binding", AsyncMock(return_value=(binding, None)))
    grant = SimpleNamespace(
        service_id=worker_id("security"),
        parent_delegation_id="parent",
        capabilities=["code_review"],
        tenant_id="tenant",
        project_id="project",
        product_id="product",
        created_by="owner",
        execution_scope={
            branch.CODE_CONSENT: branch_selection(settings, "tenant", "project", "code_review"),
            branch.CONSENT: branch_selection(settings, "tenant", "project"),
            branch.OCCURRENCE: target,
        },
        sources=[{**original, "record_type": "credential", "record_id": "aws"}, target["source_ref"]],
    )
    return SimpleNamespace(
        db=db,
        job=job,
        config=config,
        version=version,
        project=project,
        settings=settings,
        binding=binding,
        target=target,
        original=original,
        grant=grant,
    )


async def resolve(case):
    return await branch.resolve(
        case.db, tenant_id="tenant", product_id="product", project_id="project", owner_id="owner", ref=branch.target_ref(case.target)
    )


async def test_code_branch_has_its_own_selection_and_one_frozen_commit(selected):
    case = selected
    target = await resolve(case)
    assert target["selector"]["record_revision"] == "release/stable"
    assert target["source_ref"]["record_revision"] == "b" * 40
    assert target["repair_enrollment"] is None
    assert branch.occurrence_source(case.grant) == target["source_ref"]
    assert source_ref_authorized(case.grant, case.binding, target["source_ref"])
    assert not source_ref_authorized(case.grant, case.binding, case.original)
    assert not source_ref_authorized(case.grant, case.binding, {**target["source_ref"], "record_revision": "d" * 40})
    assert target_detail(target)["capability"] == "code_review"


@pytest.mark.parametrize(
    "mutation", ["continuum_consent_only", "wrong_consent", "other_capability", "extra_capability", "missing_parent", "wrong_owner"]
)
def test_other_authority_cannot_be_used_for_code_branch(selected, mutation):
    grant = selected.grant
    if mutation == "continuum_consent_only":
        del grant.execution_scope[branch.CODE_CONSENT]
    elif mutation == "wrong_consent":
        grant.execution_scope[branch.CODE_CONSENT] = grant.execution_scope[branch.CONSENT]
    elif mutation == "other_capability":
        grant.capabilities = ["vulnerability_remediation"]
    elif mutation == "extra_capability":
        grant.capabilities.append("vulnerability_remediation")
    elif mutation == "missing_parent":
        grant.parent_delegation_id = None
    else:
        grant.created_by = "other-owner"
    assert branch.occurrence_source(grant) is None
    assert not source_ref_authorized(grant, selected.binding, selected.target["source_ref"])


@pytest.mark.parametrize("mutation", ["repair_enrollment", "source_generation", "source_repin", "scope", "capability", "owner", "request"])
async def test_retained_target_rejects_tampering_and_source_changes(selected, mutation):
    case = selected
    if mutation == "repair_enrollment":
        case.target["repair_enrollment"] = {"repository_alias": "repair"}
    elif mutation == "source_generation":
        case.binding.generation += 1
    elif mutation == "source_repin":
        case.binding.observed = {"source_revision": "d" * 40}
    elif mutation == "scope":
        case.target["source_ref"]["project_id"] = "other"
    elif mutation == "capability":
        case.target["capability"] = "vulnerability_remediation"
    elif mutation == "owner":
        case.config.owner_id = "other"
    else:
        case.job.request = {**case.job.request, "capability": "vulnerability_remediation"}
        case.job.request_hash = branch.target_digest(case.job.request)
    with pytest.raises(HTTPException):
        await resolve(case)


def test_code_target_cannot_accept_arbitrary_pr_revision_or_more_sources(selected):
    body = {
        "configuration_revision": 4,
        "binding_id": "security-binding",
        "capability": "code_review",
        "sources": [selected.target["source_ref"]],
        "continuum_target": branch.target_ref(selected.target),
    }
    RunInput.model_validate(body)
    for delta in (
        {"pr_base": "a" * 40, "pr_head": "b" * 40},
        {"sources": [selected.target["source_ref"], selected.original]},
        {"capability": "threat_model"},
    ):
        with pytest.raises(ValueError):
            RunInput.model_validate({**body, **delta})


def test_run_cannot_borrow_target_from_other_assessment(selected):
    run = SimpleNamespace(
        input={
            "configuration_revision": 4,
            "binding_id": "security-binding",
            "capability": "code_review",
            "sources": [selected.target["source_ref"]],
            "continuum_target": branch.target_ref(selected.target),
        },
        admission={"continuum_target": deepcopy(selected.target)},
    )
    assert branch.matches_run(selected.grant, run)
    run.input["capability"] = "vulnerability_remediation"
    assert not branch.matches_run(selected.grant, run)
