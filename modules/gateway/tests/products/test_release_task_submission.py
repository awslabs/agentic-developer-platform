"""Both release entry points retain one Task and one latest-result link."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from src.agentauth import task_release_target
from src.auth.dependencies import get_current_user
from src.products import release_task
from src.products.models import Product, ProductOperation, ProductSourceBinding, Project
from src.products.shared_profile import resource_id
from src.shared.models.organization import User
from src.shared.models.vault import UserCredential
from src.tasks.authz import Caller
from tests.agentauth.test_task_release_settings import PROFILE, RESOURCE_ID, SOURCE, SOURCE_SHA
from tests.products.membership import add_team_member
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation

pytest_plugins = ("tests.products.test_i01",)


async def test_scheduled_release_cannot_bypass_the_central_closed_intake(monkeypatch):
    from fastapi import HTTPException

    from src.agentauth.task_admission import TaskAdmission

    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "false")
    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    repository = SimpleNamespace(accept=Mock())
    policies = SimpleNamespace(get=Mock())
    budget = SimpleNamespace(reserve_admission=AsyncMock())
    admission = TaskAdmission(repository, policies=policies, budget=budget, model_resolver=AsyncMock())
    caller = Caller(principal_id="human:owner", tenant_id="tenant", scopes=frozenset({"adp-tasks/submit"}))
    product = SimpleNamespace(id="product", tenant_id="tenant", owner_user_id="owner", revision=1, archived_at=None)
    project = SimpleNamespace(id="project", archived_at=None)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock())
    monkeypatch.setattr(release_task, "require_current_owner", AsyncMock())
    monkeypatch.setattr(release_task, "release_request", AsyncMock(return_value={"persona": "agent-task-gpt-developer"}))
    with pytest.raises(HTTPException) as refused:
        await release_task.submit_release(db, product, project, caller, revision=1, key="scheduled-occurrence", admission=admission, scheduled=True)
    assert refused.value.status_code == 503 and refused.value.detail == {"code": "prerequisite_unavailable"}
    repository.accept.assert_not_called()
    policies.get.assert_not_called()
    budget.reserve_admission.assert_not_awaited()
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.fixture
def authorized_target(db_session, monkeypatch):
    async def configure(product, project):
        credential = UserCredential(
            id="connection",
            org_id=product.tenant_id,
            product_id=product.id,
            service="aws",
            credential_type="aws_role",
            label="release-fixture",
            secret_arn="fixture-secret",
        )
        source = ProductSourceBinding(
            tenant_id=product.tenant_id,
            project_id=project.id,
            kind="environment",
            provider="aws",
            namespace="000000000000",
            native_id="us-east-1",
            credential_id=credential.id,
            status="healthy",
            desired={},
            observed={"source_revision": "verified-version"},
        )
        profile = deepcopy(PROFILE)
        profile["environments"]["staging"]["resource_id"] = resource_id(source)
        product.profile_configuration = profile
        db_session.add_all([credential, source])
        await db_session.commit()
        observe = AsyncMock(
            return_value={
                "status": "healthy",
                "observed": {
                    "observed_at": "2026-11-30T00:00:00+00:00",
                    "source_revision": "verified-version",
                    "verified_environment": {"account_id": source.namespace, "regions": [source.native_id]},
                },
            }
        )
        monkeypatch.setattr(task_release_target, "observe_aws_environment", observe)
        return source, credential, observe

    return configure


@pytest.mark.parametrize("shared_repository", [False, True])
async def test_manual_and_scheduled_release_share_task_admission_and_deduplicate(
    test_client, db_session, db_session_factory, member, monkeypatch, authorized_target, shared_repository
):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product = await db_session.get(Product, (member.org_id, created.json()["product_id"]))
    project = await db_session.get(Project, (member.org_id, created.json()["project_id"]))
    await authorized_target(product, project)
    project.configuration = {
        "release_agent_setup": {
            "target_environment_id": "staging",
            "pipeline_id": "build",
            "critical_checks": ["integration"],
            "schedule": "02:30",
            "timezone": "UTC",
            "schedule_enabled": True,
        }
    }
    await db_session.commit()
    assert RESOURCE_ID == PROFILE["delivery"]["pipelines"]["build"]["repository_id"]
    sources = [(SimpleNamespace(**vars(SOURCE), project_id=project.id), None)]
    if shared_repository:
        sources.append((SimpleNamespace(**vars(SOURCE), project_id="second-project"), None))
    monkeypatch.setattr(release_task, "product_bindings", AsyncMock(return_value=sources))
    monkeypatch.setattr(release_task, "require_current_owner", AsyncMock())
    monkeypatch.setattr(release_task.http, "require_flag", lambda _flag: None)
    monkeypatch.setattr(
        release_task, "TaskServicePolicyStore", lambda: SimpleNamespace(get=Mock(return_value={"status": "active", "task_scopes": ["submit"]}))
    )
    binding = {
        "provider": "github",
        "connection_id": "installation:42",
        "repository_id": "123",
        "repository": "example/release",
        "base_branch": "main",
        "source_revision": SOURCE_SHA,
        "path_prefixes": ["src"],
    }
    admitted = AsyncMock(
        side_effect=[
            {"task_id": "tsk_10000000-0000-4000-8000-000000000001", "status_url": "/v1/tasks/tsk_10000000-0000-4000-8000-000000000001"},
            {"task_id": "tsk_10000000-0000-4000-8000-000000000002", "status_url": "/v1/tasks/tsk_10000000-0000-4000-8000-000000000002"},
        ]
    )
    cancellation = AsyncMock()
    admission = SimpleNamespace(
        policies=SimpleNamespace(get=Mock(return_value={"repositories": {"app": binding}})), admit=admitted, cancel=cancellation
    )
    caller = Caller(principal_id="human:" + product.owner_user_id, tenant_id=member.org_id, scopes=frozenset({"adp-tasks/submit"}))
    monkeypatch.setattr(release_task, "release_owner", AsyncMock(return_value=caller))
    monkeypatch.setattr(release_task, "get_admission", lambda: admission)
    monkeypatch.setattr("src.tasks.human_authority.require_current_owner", AsyncMock())
    path = f"/v1/products/{product.id}/projects/{project.id}/release-agent"
    activated = await test_client.patch(
        path.removesuffix("/release-agent") + "/configuration",
        json={"configuration": project.configuration},
        headers=mutation(product.revision, "release_activate_123456"),
    )
    assert activated.status_code == 200, activated.text
    await db_session.refresh(product)
    run = await test_client.post(path + "/runs", json={"expected_revision": product.revision}, headers={"Idempotency-Key": "release-now-123456"})
    assert run.status_code == 200, run.text
    manual = run.json()
    tick = datetime(2026, 11, 30, 2, 30, tzinfo=UTC)
    await release_task.admit_scheduled_occurrences(db_session_factory, now=tick, admission=admission)
    await release_task.admit_scheduled_occurrences(db_session_factory, now=tick, admission=admission)
    latest = await release_task.latest_release(db_session, product, project)
    scheduled = latest.receipt
    visible = await test_client.get(path + "/latest")
    assert visible.status_code == 200 and visible.json()["latest"] == scheduled
    assert manual["task_id"] != scheduled["task_id"]
    assert scheduled["scheduled"] is True and manual["scheduled"] is False
    assert admitted.await_count == 2
    assert [call.kwargs["submit"] for call in admitted.await_args_list][0] == admitted.await_args_list[1].kwargs["submit"]
    assert admitted.await_args_list[0].kwargs["submit"]["inputs"] == {
        "repository_binding": "app",
        "release": {"configuration_revision": product.revision},
    }
    assert len((await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "releaseTask"))).all()) == 2
    project.configuration = {"release_agent_setup": {**project.configuration["release_agent_setup"], "schedule_enabled": False}}
    await db_session.commit()
    await release_task.admit_scheduled_occurrences(db_session_factory, now=tick, admission=admission)
    assert admitted.await_count == 2
    assert cancellation.await_count == 0
    assert (await release_task.latest_release(db_session, product, project)).receipt == scheduled
    product.revision += 1
    await db_session.commit()
    stale = await test_client.post(
        path + "/runs", json={"expected_revision": product.revision - 1}, headers={"Idempotency-Key": "release-stale-123456"}
    )
    assert stale.status_code == 412 and stale.json()["detail"]["code"] == "stale_revision"
    assert admitted.await_count == 2
    project.configuration = {
        "release_agent_setup": {**project.configuration["release_agent_setup"], "schedule_enabled": True, "pipeline_id": "removed"}
    }
    await db_session.commit()
    await release_task.admit_scheduled_occurrences(db_session_factory, now=tick, admission=admission)
    assert admitted.await_count == 2
    assert cancellation.await_count == 0


@pytest.mark.parametrize("source_failure", ["absent", "foreign_repository", "ambiguous_enrollment"])
async def test_missing_target_and_revoked_source_deny_activation_run_and_tick(
    test_client, db_session, db_session_factory, member, monkeypatch, authorized_target, source_failure
):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    product = await db_session.get(Product, (member.org_id, created.json()["product_id"]))
    project = await db_session.get(Project, (member.org_id, created.json()["project_id"]))
    await authorized_target(product, project)
    path = f"/v1/products/{product.id}/projects/{created.json()['project_id']}"
    caller = Caller(principal_id="human:" + product.owner_user_id, tenant_id=member.org_id, scopes=frozenset({"adp-tasks/submit"}))
    binding = {
        "provider": "github",
        "connection_id": "installation:42",
        "repository_id": "123",
        "repository": "example/release",
        "base_branch": "main",
        "source_revision": SOURCE_SHA,
        "path_prefixes": ["src"],
    }
    admitted = AsyncMock()
    admission = SimpleNamespace(policies=SimpleNamespace(get=Mock(return_value={"repositories": {"app": binding}})), admit=admitted)
    monkeypatch.setattr(release_task, "get_admission", lambda: admission)
    monkeypatch.setattr(release_task, "release_owner", AsyncMock(return_value=caller))
    monkeypatch.setattr(release_task, "require_current_owner", AsyncMock())
    monkeypatch.setattr("src.tasks.human_authority.require_current_owner", AsyncMock())
    monkeypatch.setattr(release_task.http, "require_flag", lambda _flag: None)
    monkeypatch.setattr(
        release_task, "TaskServicePolicyStore", lambda: SimpleNamespace(get=Mock(return_value={"status": "active", "task_scopes": ["submit"]}))
    )
    monkeypatch.setattr(release_task, "product_bindings", AsyncMock(return_value=[(SOURCE, None)]))
    setup = {"target_environment_id": "removed", "pipeline_id": "build", "schedule": "02:30", "timezone": "UTC"}
    enabled = {**setup, "schedule_enabled": True}
    activate = await test_client.patch(
        path + "/configuration", json={"configuration": {"release_agent_setup": enabled}}, headers=mutation(1, "release_activation_01")
    )
    assert activate.status_code == 422 and activate.json()["detail"]["code"] == "release_setup_unavailable"
    draft = await test_client.patch(
        path + "/configuration", json={"configuration": {"release_agent_setup": setup}}, headers=mutation(1, "release_draft_invalid_01")
    )
    assert draft.status_code == 200, draft.text
    run = await test_client.post(
        path + "/release-agent/runs", json={"expected_revision": draft.json()["revision"]}, headers={"Idempotency-Key": "release-invalid-target-01"}
    )
    assert run.status_code == 422 and run.json()["detail"]["code"] == "release_setup_unavailable"
    assert admitted.await_count == 0
    valid = await test_client.patch(
        path + "/configuration",
        json={"configuration": {"release_agent_setup": {**enabled, "target_environment_id": "staging"}}},
        headers=mutation(2, "release_activation_02"),
    )
    assert valid.status_code == 200, valid.text
    if source_failure == "absent":
        monkeypatch.setattr(release_task, "product_bindings", AsyncMock(return_value=[]))
    elif source_failure == "foreign_repository":
        source = SimpleNamespace(**{**vars(SOURCE), "namespace": "other-owner"})
        monkeypatch.setattr(release_task, "product_bindings", AsyncMock(return_value=[(source, None)]))
    else:
        admission.policies.get.return_value = {"repositories": {"app": binding, "other": {**binding, "connection_id": "installation:43"}}}
    await release_task.admit_scheduled_occurrences(db_session_factory, now=datetime(2026, 11, 30, 2, 30, tzinfo=UTC), admission=admission)
    denied = await test_client.post(
        path + "/release-agent/runs", json={"expected_revision": valid.json()["revision"]}, headers={"Idempotency-Key": "release-revoked-source-01"}
    )
    assert denied.status_code == 422 and admitted.await_count == 0


@pytest.mark.parametrize("failure", ["absent", "revoked", "foreign_owner", "deleted_credential", "denied_observation"])
async def test_target_authority_denies_activation_manual_and_scheduled_admission(
    test_client, db_session, db_session_factory, member, monkeypatch, authorized_target, failure
):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    product = await db_session.get(Product, (member.org_id, created.json()["product_id"]))
    project = await db_session.get(Project, (member.org_id, created.json()["project_id"]))
    source, credential, observe = await authorized_target(product, project)
    setup = {"target_environment_id": "staging", "pipeline_id": "build", "schedule": "02:30", "timezone": "UTC", "schedule_enabled": True}
    caller = Caller(principal_id="human:" + product.owner_user_id, tenant_id=member.org_id, scopes=frozenset({"adp-tasks/submit"}))
    binding = {
        "provider": "github",
        "connection_id": "installation:42",
        "repository_id": "123",
        "repository": "example/release",
        "base_branch": "main",
        "source_revision": SOURCE_SHA,
        "path_prefixes": ["src"],
    }
    admission = SimpleNamespace(policies=SimpleNamespace(get=Mock(return_value={"repositories": {"app": binding}})), admit=AsyncMock())
    monkeypatch.setattr(release_task, "get_admission", lambda: admission)
    monkeypatch.setattr(release_task, "release_owner", AsyncMock(return_value=caller))
    monkeypatch.setattr(release_task, "require_current_owner", AsyncMock())
    monkeypatch.setattr("src.tasks.human_authority.require_current_owner", AsyncMock())
    monkeypatch.setattr(release_task.http, "require_flag", lambda _flag: None)
    monkeypatch.setattr(
        release_task, "TaskServicePolicyStore", lambda: SimpleNamespace(get=Mock(return_value={"status": "active", "task_scopes": ["submit"]}))
    )
    monkeypatch.setattr(release_task, "product_bindings", AsyncMock(return_value=[(SOURCE, None)]))
    path = f"/v1/products/{product.id}/projects/{project.id}"
    activated = await test_client.patch(
        path + "/configuration", json={"configuration": {"release_agent_setup": setup}}, headers=mutation(1, "target_authority_activate")
    )
    assert activated.status_code == 200, activated.text
    if failure == "absent":
        await db_session.delete(source)
    elif failure == "revoked":
        source.status = "revoked"
    elif failure == "foreign_owner":
        credential.product_id = None
        credential.user_id = "other-owner"
    elif failure == "deleted_credential":
        credential.deletion_completed_at = datetime.now(UTC)
    else:
        observe.return_value = {"status": "revoked"}
    await db_session.commit()
    denied_activation = await test_client.patch(
        path + "/configuration", json={"configuration": {"release_agent_setup": setup}}, headers=mutation(2, "target_authority_reactivate")
    )
    denied_run = await test_client.post(
        path + "/release-agent/runs", json={"expected_revision": 2}, headers={"Idempotency-Key": "target-authority-run"}
    )
    for response in (denied_activation, denied_run):
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "release_setup_unavailable"
    await release_task.admit_scheduled_occurrences(db_session_factory, now=datetime(2026, 11, 30, 2, 30, tzinfo=UTC), admission=admission)
    admission.admit.assert_not_awaited()
    assert (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "releaseTask"))).all() == []


async def test_read_only_member_cannot_save_activate_remove_or_run(test_client, db_session, app, member, monkeypatch):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    root = f"/v1/products/{product_id}/projects/{project_id}"
    setup = {"target_environment_id": "staging", "pipeline_id": "build", "schedule": "02:30", "timezone": "UTC", "schedule_enabled": False}
    owner_save = await test_client.patch(
        root + "/configuration", json={"configuration": {"release_agent_setup": setup}}, headers=mutation(1, "release_owner_draft_01")
    )
    assert owner_save.status_code == 200, owner_save.text
    teammate = member.model_copy(update={"user_id": "readonly-team-member"})
    db_session.add(User(id=teammate.user_id, org_id=teammate.org_id, team_id=teammate.team_id, email="readonly@example.test"))
    await add_team_member(db_session, teammate, team_id=member.team_id)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: teammate
    assert (await test_client.get(root)).status_code == 200
    admission = Mock(side_effect=AssertionError("read-only member reached Task admission"))
    monkeypatch.setattr(release_task, "get_admission", admission)
    for index, configuration in enumerate(
        (
            {"release_agent_setup": setup},
            {"release_agent_setup": {**setup, "schedule_enabled": True}},
            {},
        )
    ):
        response = await test_client.patch(
            root + "/configuration",
            json={"configuration": configuration},
            headers=mutation(2, f"readonly_release_change_{index:02d}"),
        )
        assert response.status_code == 403 and response.json()["detail"]["code"] == "release_owner_required"
    run = await test_client.post(root + "/release-agent/runs", json={"expected_revision": 2}, headers={"Idempotency-Key": "readonly_release_run_01"})
    assert run.status_code == 403 and run.json()["detail"]["code"] == "release_owner_required"
    admission.assert_not_called()
    assert (await test_client.get(root)).json()["configuration"]["release_agent_setup"]["schedule_enabled"] is False
    assert (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "releaseTask"))).all() == []
