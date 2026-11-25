"""Branch repair scope is enforced by the real atomic Security admission path."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.admission import persist_admission

from src.agentauth.task_repository_policy import repositories, repository_digest
from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_security_admission import require_current_security_admission
from tests.agentauth.test_task_repository_policy import remediation_binding
from tests.products import test_continuum_branch_target as targets
from tests.products.test_l5_security_admission_fence import admission_counts

consent_fixture = targets.consent_fixture
l5_owner = targets.l5_owner
prepared_security = targets.prepared_security
branch_fixture = targets.branch_fixture


@pytest.mark.parametrize("change", [None, "extra_path", "foreign_source", "empty_manifest", "policy_changed", "policy_disabled"])
async def test_branch_scope_checked_before_execution_rows_commit(branch_fixture, db_session, db_session_factory, monkeypatch, change):
    fixture = branch_fixture
    repository = {"provider": "github", "connection_id": "installation:17", "repository_id": "27", "repository": "example/repository"}
    policy = {
        "status": "active",
        "allowed_personas": ["agent-task-gpt-developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {
            "product-repo": {
                **remediation_binding(),
                **repository,
                "base_branch": fixture.selector["record_revision"],
                "continuum_branch_source": True,
                "path_prefixes": ["src"],
            }
        },
    }
    enrollment = {
        "repository_alias": "product-repo",
        "repository": repository,
        "base_branch": fixture.selector["record_revision"],
        "path_prefixes": ["src"],
        "auto_merge_allowed": False,
        "repository_policy_sha256": repository_digest({"alias": "product-repo", "binding": repositories(policy)["product-repo"]}),
    }
    monkeypatch.setattr("src.l5_continuum_task_source.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    monkeypatch.setattr("src.l5_security_remediation.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore", lambda: SimpleNamespace(get=lambda **kwargs: policy))
    limits = {
        "deadline_seconds": 600,
        "max_provider_attempts": 1,
        "max_polls": 10,
        "concurrency": 1,
        "max_cost": "1.00",
        "currency": "USD",
        "policy_ref": {**fixture.source, "record_type": "policy"},
    }
    fixture.version.settings = {**fixture.version.settings, "limits": limits}
    await db_session.commit()
    prepared = await targets.capture(fixture)
    target = await targets.resolve(fixture, prepared)
    await db_session.refresh(fixture.base.binding)
    await db_session.refresh(fixture.base.credential)
    grant = await issue_l5_work_delegation(
        db_session,
        fixture.owner,
        fixture.base.parent,
        fixture.base.credential,
        fixture.base.binding,
        fixture.base.run.admission["connection_ref"],
        [target["source_ref"]],
        "vulnerability_remediation",
        600,
        "submit",
        target["idempotency_key"],
        continuum_branch_occurrence=target,
    )
    await db_session.commit()
    run = fixture.base.run
    run.input = deepcopy(prepared["input"])
    run.admission = {
        **run.admission,
        "delegation_id": grant.id,
        "delegation_version": grant.revision,
        "continuum_target": target,
        "limits": limits,
        "configuration_hash": fixture.version.hash,
    }
    run.manifest = {"files": [{"path": "src/application.py", "source_ref": target["source_ref"]}]}
    if change == "extra_path":
        run.manifest["files"].append({"path": "private/key.pem", "source_ref": target["source_ref"]})
    elif change == "foreign_source":
        run.manifest["files"][0]["source_ref"] = {**target["source_ref"], "record_revision": "e" * 40}
    elif change == "empty_manifest":
        run.manifest = None
    elif change == "policy_changed":
        policy["repositories"]["product-repo"]["path_prefixes"] = ["src", "private"]
    elif change == "policy_disabled":
        policy["status"] = "disabled"

    if change is None:
        await persist_admission(db_session, run, fixture.base.receipt, fixture.base.work, admission_guard=require_current_security_admission)
        assert await admission_counts(db_session_factory) == [1, 1, 1]
    else:
        with pytest.raises(HTTPException) as rejected:
            await persist_admission(db_session, run, fixture.base.receipt, fixture.base.work, admission_guard=require_current_security_admission)
        assert rejected.value.status_code == 409
        assert rejected.value.detail["code"] == "remediation_branch_scope_changed"
        assert await admission_counts(db_session_factory) == [0, 0, 0]
