"""A moving branch enrollment can only produce a retained, immutable repair pin."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.agentauth.task_repository_policy import (
    freeze_repository,
    repositories,
    require_current_repository,
    validate_frozen_repository,
)
from tests.agentauth.test_task_repository_policy import BINDING, remediation_binding


def enrollment():
    return {
        "repositories": {
            "app": {
                **remediation_binding(),
                "path_prefixes": ["src"],
                "continuum_branch_source": True,
            }
        }
    }


def source(commit="a" * 40):
    ref = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "connection",
        "record_id": "456",
        "record_type": "repository_commit",
        "record_revision": commit,
    }
    return {
        "target": {
            "source_ref": ref,
            "selector": {**ref, "record_type": "repository_branch", "record_revision": "main"},
        },
        "repository": {key: BINDING[key] for key in ("provider", "repository_id", "repository", "connection_id")},
    }


def test_branch_requires_explicit_enrollment_and_host_verified_target():
    policy = enrollment()
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app", "continuum_remediation": source()}, policy)
    frozen = freeze_repository({"repository_binding": "app"}, policy, continuum_source=source())
    assert frozen["binding"]["source_revision"] == "a" * 40
    assert "source_revision" not in policy["repositories"]["app"]
    validate_frozen_repository(frozen)
    require_current_repository(frozen, policy)
    later = freeze_repository({"repository_binding": "app"}, policy, continuum_source=source("b" * 40))
    assert later["binding"]["source_revision"] == "b" * 40
    assert frozen["binding"]["source_revision"] == "a" * 40
    assert frozen["binding"]["validation_checks"] == later["binding"]["validation_checks"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("base_branch", "release"),
        ("path_prefixes", ["other"]),
        ("connection_id", "installation:987"),
        ("continuum_branch_source", False),
        ("remediation_auto_merge", True),
    ],
)
def test_changed_branch_enrollment_revokes_existing_task(field, value):
    policy = enrollment()
    frozen = freeze_repository({"repository_binding": "app"}, policy, continuum_source=source())
    policy["repositories"]["app"][field] = value
    with pytest.raises(ValueError):
        require_current_repository(frozen, policy)


@pytest.mark.parametrize("change", ["repository", "branch", "commit", "connection", "unscoped", "empty", "missing"])
def test_target_cannot_retarget_or_expand_enrollment(change):
    evidence = source()
    if change == "repository":
        evidence["repository"]["repository_id"] = "999"
    elif change == "branch":
        evidence["target"]["selector"]["record_revision"] = "release"
    elif change == "commit":
        evidence["target"]["source_ref"]["record_revision"] = "main"
    elif change == "connection":
        evidence["target"]["source_ref"]["source_connection_id"] = "foreign"
    elif change == "unscoped":
        evidence["target"]["selector"].pop("tenant_id")
        evidence["target"]["source_ref"].pop("tenant_id")
    elif change == "empty":
        evidence["repository"] = {}
    else:
        evidence["target"] = None
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app"}, enrollment(), continuum_source=evidence)


def test_standing_policy_cannot_supply_a_derived_pin_or_change_legacy_digest():
    policy = enrollment()
    policy["repositories"]["app"]["source_revision"] = "a" * 40
    with pytest.raises(ValueError):
        repositories(policy)
    old = {"repositories": {"app": deepcopy(BINDING)}}
    frozen = freeze_repository({"repository_binding": "app"}, old)
    old["repositories"]["app"]["continuum_branch_source"] = False
    assert freeze_repository({"repository_binding": "app"}, old) == frozen
    require_current_repository(frozen, old)


def test_explicit_whole_repository_branch_enrollment_still_pins_one_scan_revision():
    policy = enrollment()
    policy["repositories"]["app"].pop("path_prefixes")
    frozen = freeze_repository({"repository_binding": "app"}, policy, continuum_source=source())
    assert frozen["binding"]["source_revision"] == "a" * 40
    assert not frozen["binding"].get("path_prefixes")
    require_current_repository(frozen, policy)


@pytest.fixture
def task_case(monkeypatch):
    from l5_services.models.evidence import AssessmentResult

    from src import l5_continuum_task_source as flow

    selected = source()
    proof = {"target_id": "target", "target_sha256": "c" * 64}
    submit = {
        "persona": "agent-task-gpt-developer",
        "product_id": "product",
        "project_id": "project",
        "inputs": {
            "repository_binding": "app",
            "continuum_remediation": {
                "result_id": "result",
                "artifact_id": "patch",
                "source_ref": selected["target"]["source_ref"],
                "continuum_target": proof,
            },
        },
        "instructions": "Repair the recorded finding.",
    }
    run = SimpleNamespace(
        product_id="product", project_id="project", input={"sources": [selected["target"]["source_ref"]], "continuum_target": proof}
    )
    result = SimpleNamespace(run_id="run")

    async def get(model, key, **kwargs):
        assert key[0] == "tenant"
        return result if model is AssessmentResult else run

    db = SimpleNamespace(get=AsyncMock(side_effect=get))
    root = SimpleNamespace(receipt={"task_request": deepcopy(submit), "idempotency_key": "prepared-key"})
    rows = AsyncMock(return_value=(root, root, []))
    monkeypatch.setattr("l5_services.continuum_attempts.resolve_row", rows)
    actor = SimpleNamespace(user_id="owner", org_id="tenant")
    monkeypatch.setattr("src.shared.identity.product_authority.stored_product_actor", AsyncMock(return_value=actor))
    target = AsyncMock(return_value=selected["target"])
    monkeypatch.setattr(flow, "run_target", target)
    repository = AsyncMock(return_value=selected["repository"])
    monkeypatch.setattr("src.l5_security_remediation.source_repository", repository)
    return SimpleNamespace(
        flow=flow,
        selected=selected,
        submit=submit,
        run=run,
        root=root,
        db=db,
        target=target,
        repository=repository,
        caller=SimpleNamespace(tenant_id="tenant", principal_id="human:owner"),
    )


async def test_task_pin_is_derived_from_original_scan_and_exact_prepared_request(task_case):
    case = task_case
    resolved = await case.flow.task_source(caller=case.caller, submit=case.submit, idempotency_key="prepared-key", db=case.db)
    assert resolved == case.selected
    case.target.assert_awaited_once()
    case.repository.assert_awaited_once()


@pytest.mark.parametrize("change", ["source", "proof", "product", "instructions", "key", "principal", "persona"])
async def test_task_inputs_cannot_forge_branch_source_authority(task_case, change):
    case = task_case
    submit = deepcopy(case.submit)
    key = "prepared-key"
    if change == "source":
        submit["inputs"]["continuum_remediation"]["source_ref"]["record_revision"] = "b" * 40
    elif change == "proof":
        submit["inputs"]["continuum_remediation"]["continuum_target"]["target_sha256"] = "d" * 64
    elif change == "product":
        submit["product_id"] = "foreign"
    elif change == "instructions":
        submit["instructions"] = "Run unrelated work."
    elif change == "key":
        key = "new-key"
    elif change == "principal":
        case.caller.principal_id = "service:owner"
    else:
        submit["persona"] = "agent-task-investigator"
    with pytest.raises(HTTPException):
        await case.flow.task_source(caller=case.caller, submit=submit, idempotency_key=key, db=case.db)
    case.target.assert_not_awaited()
    case.repository.assert_not_awaited()


@pytest.mark.parametrize("change", [None, "extra_path", "foreign_source", "empty_manifest", "policy_change", "policy_disabled"])
async def test_final_native_fence_requires_current_enrollment_and_complete_source_scope(monkeypatch, change):
    from src import l5_continuum_task_source as flow
    from src.agentauth.task_repository_policy import repository_digest

    policy = {**enrollment(), "status": "active", "allowed_personas": ["agent-task-gpt-developer"], "task_scopes": ["submit", "read", "artifacts"]}
    selected = source()
    target = selected["target"]
    target["repair_enrollment"] = {
        "repository_alias": "app",
        "repository": selected["repository"],
        "repository_policy_sha256": repository_digest({"alias": "app", "binding": repositories(policy)["app"]}),
    }
    run = SimpleNamespace(
        tenant_id="tenant",
        admission={"scope": {"owner_id": "owner"}},
        manifest={"files": [{"path": "src/application.py", "source_ref": target["source_ref"]}]},
    )
    if change == "extra_path":
        run.manifest["files"].append({"path": "private/key.pem", "source_ref": target["source_ref"]})
    elif change == "foreign_source":
        run.manifest["files"][0]["source_ref"] = {**target["source_ref"], "record_revision": "b" * 40}
    elif change == "empty_manifest":
        run.manifest = None
    elif change == "policy_change":
        policy["repositories"]["app"]["path_prefixes"] = ["src", "private"]
    elif change == "policy_disabled":
        policy["status"] = "disabled"
    monkeypatch.setattr(flow, "run_target", AsyncMock(return_value=target))
    monkeypatch.setattr("src.shared.identity.product_authority.stored_product_actor", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore", lambda: SimpleNamespace(get=lambda **kwargs: policy))
    if change is None:
        await flow.require_target_repair_scope(SimpleNamespace(), run, files=(run.manifest or {}).get("files"))
    else:
        with pytest.raises(HTTPException) as caught:
            await flow.require_target_repair_scope(SimpleNamespace(), run, files=(run.manifest or {}).get("files"))
        assert caught.value.detail["code"] == "remediation_branch_scope_changed"
