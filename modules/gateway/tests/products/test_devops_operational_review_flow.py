"""Mounted owner API -> budget admission -> durable worker/broker collection.

Only native workload proof/SDK transport and queue delivery are faked. Product
ownership, current scope, owner consent, child grant, budget and work permits
cross their real boundaries.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.adapters.devops.operational_reviews import ReviewTask
from l5_services.api.configuration import view
from l5_services.models import AssessmentResult, Binding, ConfigurationVersion, Finding, Run, Work
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from l5_services.workers.execution import ExecutionService
from l5_services.workers.operational_reviews import execute_operational_review
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.auth.aws_connection_authority import connection_binding
from src.budget.devops_budget import entity_id
from src.budget.native_service_budget import policy_reference
from src.internal.l5_credential_routes import CredentialSessionRequest, get_l5_work_authorizer
from src.shared.models.budget import BudgetConfig
from src.shared.models.vault import CredentialServiceDelegation
from tests.products import test_l5_owner_delegation as owner_cases

l5_owner = owner_cases.l5_owner
consent_fixture = owner_cases.consent_fixture


@pytest.fixture
async def review_fixture(test_client, db_session, consent_fixture, l5_owner, monkeypatch):
    fixture = consent_fixture
    configuration, version = fixture["configurations"]["devops"]
    credential = fixture["credential"]
    credential.agent_consent = True
    credential.scopes = {**credential.scopes, "source": "imported_role"}
    credential.aws_verified_binding = connection_binding(credential)
    resource = {
        **fixture["reference"],
        "record_type": "resource",
        "record_id": "arn:aws:ecs:us-east-1:123456789012:service/demo/demo",
        "record_revision": "c" * 64,
    }
    scope = view(configuration, version)["scope"]
    budget = BudgetConfig(
        org_id=l5_owner.org_id,
        entity_type="native_service",
        entity_id=entity_id(scope),
        period_type="daily",
        enforcement_mode="hard",
        budget_amount_usd=Decimal("10"),
        updated_at=datetime.now(UTC),
    )
    db_session.add(budget)
    await db_session.flush()
    version.settings = {
        **version.settings,
        "capabilities": ["investigation", "prevention"],
        "devops": {**version.settings["devops"], "operational_review": {"mode": "read_only", "schedule_mode": "bounded_once"}},
        "limits": {"max_cost": "5", "max_polls": 60, "policy_ref": policy_reference(budget, fixture["project_id"])},
    }
    native = {**fixture["reference"], "record_type": "agent_space", "record_id": "selected-space"}
    binding = Binding(
        tenant_id=l5_owner.org_id,
        product_id=fixture["product_id"],
        project_id=fixture["project_id"],
        binding_id=str(uuid4()),
        configuration_id=configuration.configuration_id,
        service_id="devops",
        scope=scope,
        revision=1,
        generation=1,
        state="ready",
        ownership="customer_linked",
        connection_ref=fixture["reference"],
        connection_key="devops",
        native_resource_ref=native,
        provider_identity={"account_id": "123456789012", "region": "us-east-1", "role_arn": credential.scopes["role_arn"]},
        readiness=[],
        gaps=[],
    )
    db_session.add(binding)
    await db_session.commit()
    # Fixture native proof is scoped to the same selected resource; identity and
    # owner-scope enforcement are real below, not mocked backend authority.
    refs = AsyncMock(return_value=[resource])
    monkeypatch.setattr("src.l5_devops_resources.require_workload_refs", refs)
    monkeypatch.setattr("src.l5_devops_operational_reviews.require_workload_refs", refs)
    native_adapter = Mock()
    native_adapter.create.return_value = {"asset_id": "asset", "version": 1, "definition_hash": "test", "prompt_sha256": "test"}
    native_adapter.asset.return_value = native_adapter.create.return_value
    native_adapter.create_trigger.return_value = "trigger"
    monkeypatch.setattr("src.l5_devops_operational_reviews.OperationalReviewService.adapter", AsyncMock(return_value=native_adapter))
    publisher = AsyncMock()
    monkeypatch.setattr("src.l5_integration.service_publisher", lambda service: publisher if service == "devops" else None)
    path = fixture["path"] + "/devops"
    preview = await test_client.get(path + "/delegation-scope", params={"binding_id": binding.binding_id})
    assert preview.status_code == 200, preview.text
    response = await test_client.post(
        path + "/delegations",
        json={
            "scope_digest": preview.json()["scope_digest"],
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            "binding_id": binding.binding_id,
        },
        headers={"If-Match": preview.headers["etag"], "Idempotency-Key": "explicit_review_consent_0001"},
    )
    assert response.status_code == 200, response.text
    parent = await db_session.get(CredentialServiceDelegation, response.json()["delegation_id"], populate_existing=True)
    return SimpleNamespace(
        **fixture,
        configuration=configuration,
        version=version,
        binding=binding,
        resource=resource,
        adapter=native_adapter,
        verified_refs=refs,
        publisher=publisher,
        parent=parent,
        root=path + "/bindings/" + binding.binding_id + "/operational-reviews",
    )


async def create(client, fixture, *, key="operational_review_create_01", actions=("ecs:DescribeServices",)):
    return await client.post(
        fixture.root,
        json={
            "configuration_revision": 1,
            "name": "availability",
            "policy_markdown": "AV-1: The service must have at least two desired tasks.",
            "resource_arns": [fixture.resource["record_id"]],
            "tools": list(actions),
        },
        headers={"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": key},
    )


@pytest.mark.parametrize(("cleanup_state", "provider_trigger_status"), [("paused", "Inactive"), ("schedule_exhausted", "Active")])
async def test_owner_schedule_is_collected_by_real_scoped_worker_and_retains_identity(
    test_client, db_session, review_fixture, cleanup_state, provider_trigger_status
):
    fixture = review_fixture
    response = await create(test_client, fixture)
    assert response.status_code == 200, response.text
    review_id = response.json()["review_id"]
    assert (await create(test_client, fixture)).json()["review_id"] == review_id
    assert fixture.adapter.create.call_count == 1
    at = (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0)
    path = fixture.root + "/" + review_id + "/runs"
    body = {"configuration_revision": 1, "scheduled_at": at.isoformat(), "max_cost": "5", "mode": "once"}
    headers = {"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": "operational_review_schedule_01"}
    response = await test_client.post(path, json=body, headers=headers)
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    assert (await test_client.post(path, json=body, headers=headers)).json()["run_id"] == run_id
    assert fixture.adapter.create_trigger.call_count == 1
    run = await db_session.get(Run, (fixture.binding.tenant_id, run_id), populate_existing=True)
    child = await db_session.get(CredentialServiceDelegation, run.admission["delegation_id"], populate_existing=True)
    assert child.parent_delegation_id == fixture.parent.id and child.capabilities == ["prevention"]
    assert child.execution_scope == fixture.parent.execution_scope
    assert child.operations == ["product:read", "credential:session"]
    original_admission, original_deadline = dict(run.admission), run.deadline_at
    work = await db_session.scalar(select(Work).where(Work.run_id == run_id))
    # Make the already admitted collection due in the offline clock; no real
    # native schedule or task is submitted by this test.
    work.due_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    task = {"taskId": "task", "executionId": "execution", "status": "COMPLETED"}
    observed_at = at + timedelta(minutes=2)
    assert at + timedelta(minutes=1) <= observed_at < original_deadline.replace(tzinfo=UTC)
    retirement = {
        "state": cleanup_state,
        "provider_trigger_status": provider_trigger_status,
        "no_future_scheduled_occurrences": True,
        "delivery_retries": "not_asserted_absent",
        "scheduled_at": at.isoformat(),
        "scheduled_minute_ended_at": (at + timedelta(minutes=1)).isoformat(),
        "observed_at": observed_at.isoformat(),
        "native_task_id": "task",
        "native_execution_id": "execution",
        "native_task_status": "COMPLETED",
    }
    collector = Mock(
        asset=Mock(return_value=fixture.adapter.create.return_value),
        task=Mock(return_value=ReviewTask(task, "execution")),
        retire_trigger=Mock(return_value=retirement),
        collect=Mock(
            return_value={
                "kind": "devops_operational_review",
                "review_id": review_id,
                "native_asset_ref": fixture.adapter.create.return_value,
                "native_trigger_id": "trigger",
                "trigger": {"status": provider_trigger_status},
                "trigger_retirement": retirement,
                "task": task,
                "journal_records": [{"content": "AV-1 failed: desired count 1"}],
                "operational_recommendations": [{"recommendationId": "recommendation", "title": "Add a second desired task"}],
            }
        ),
    )
    permits = []

    async def authorize(selected_run, claim, operation):
        assert operation == "operational_review"
        async with sessions() as db:
            grant = await db.get(CredentialServiceDelegation, child.id, populate_existing=True)
            request = CredentialSessionRequest(
                delegation_id=grant.id,
                delegation_revision=grant.revision,
                operation_id=selected_run.run_id,
                attempt_id=claim.work_id,
                lease_owner=claim.owner,
                lease_fence=claim.fence,
                connection_ref={**fixture.reference, "record_type": "credential"},
            )
            permit = await get_l5_work_authorizer(db)(grant, request)
            permits.append(json.loads(permit.session_policy))
            return Mock()

    service = ExecutionService(sessions, None, None, fixture.publisher, authorize, clock=lambda: observed_at, service_id="devops")
    assert await execute_operational_review(
        service, {"schema_version": "1.0", "work_id": work.work_id, "generation": 1}, adapter_factory=Mock(return_value=collector)
    )
    response = await test_client.get(fixture.root)
    scheduled = response.json()["reviews"][0]["runs"][0]
    assert scheduled["run_id"] == run_id and scheduled["state"] == "completed" and scheduled["result_id"]
    assert scheduled["cleanup_state"] == cleanup_state and scheduled["native_execution_id"] == "execution"
    assert scheduled["native_task_id"] == "task" and scheduled["native_trigger_id"] == "trigger"
    stored_run = await db_session.get(Run, (fixture.binding.tenant_id, run_id), populate_existing=True)
    stored_review = await db_session.get(DevopsOperationalReviewRun, (fixture.binding.tenant_id, run_id), populate_existing=True)
    report = await db_session.get(AssessmentResult, (fixture.binding.tenant_id, scheduled["result_id"]))
    assert (stored_run.state, stored_run.provider_state, stored_review.cleanup_state) == ("succeeded", "completed", cleanup_state)
    assert stored_run.admission == original_admission and stored_run.deadline_at == original_deadline
    assert stored_run.monitoring["operational_review_retirement"] == retirement
    assert stored_run.monitoring["operational_review"] == scheduled
    assert report.payload["trigger_retirement"] == retirement
    assert report.payload["trigger"]["status"] == provider_trigger_status
    assert report.payload["native_job_ref"] == stored_run.native_job_ref
    collector.retire_trigger.assert_called_once()
    collector.pause_trigger.assert_not_called()
    collector.create_trigger.assert_not_called()
    assert len(permits) == 1 and "aidevops:CreateTrigger" not in permits[0]["Statement"][0]["Action"]
    assert "aidevops:ListExecutions" in permits[0]["Statement"][0]["Action"]
    assert await db_session.scalar(select(func.count()).select_from(AssessmentResult)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Finding)) == 1
    assert await db_session.scalar(select(func.count()).select_from(BudgetConfig).where(BudgetConfig.entity_type == "org")) == 0


async def test_revocation_rejects_mounted_create_before_any_native_effect(test_client, db_session, review_fixture):
    fixture = review_fixture
    fixture.parent.revoked_at = datetime.now(UTC)
    await db_session.commit()
    response = await create(test_client, fixture)
    assert response.status_code == 403, response.text
    fixture.adapter.create.assert_not_called()
    assert await db_session.scalar(select(func.count()).select_from(DevopsOperationalReview)) == 0


async def test_review_requires_selected_actions_in_verified_reader_before_creation(test_client, db_session, review_fixture):
    fixture = review_fixture

    async def selected_reader(*args, diagnostic_actions=None, **kwargs):
        if diagnostic_actions and diagnostic_actions != ["ecs:DescribeServices"]:
            raise HTTPException(409, detail={"code": "diagnostic_read_scope_missing"})
        return [fixture.resource]

    fixture.verified_refs.side_effect = selected_reader
    response = await create(test_client, fixture, actions=("ecs:DescribeServices", "ecs:DescribeTaskDefinition"))
    assert response.status_code == 409 and "diagnostic_read_scope_missing" in response.text
    fixture.adapter.create.assert_not_called()
    assert await db_session.scalar(select(func.count()).select_from(DevopsOperationalReview)) == 0
    response = await create(test_client, fixture)
    assert response.status_code == 200, response.text
    assert fixture.verified_refs.call_args.kwargs["diagnostic_actions"] == ["ecs:DescribeServices"]
    assert fixture.adapter.create.call_count == 1


@pytest.mark.parametrize("changed", ["removed", "replacement", "actions"])
async def test_schedule_revalidates_retained_review_scope_before_native_reads_or_budget(
    test_client, db_session, review_fixture, monkeypatch, changed
):
    fixture = review_fixture
    created = await create(test_client, fixture)
    assert created.status_code == 200, created.text

    async def current_resources(*args, diagnostic_actions=None, **kwargs):
        if changed == "actions" and diagnostic_actions:
            assert diagnostic_actions == ["ecs:DescribeServices"]
            raise HTTPException(409, detail={"code": "diagnostic_read_scope_missing"})
        return [] if changed == "removed" else [{**fixture.resource, "record_id": "arn:aws:ecs:us-east-1:123456789012:service/other/other"}]

    fixture.verified_refs.side_effect = current_resources
    budget = AsyncMock()
    monkeypatch.setattr("src.l5_devops_operational_reviews.require_devops_budget", budget)
    response = await test_client.post(
        fixture.root + "/" + created.json()["review_id"] + "/runs",
        json={
            "configuration_revision": 1,
            "scheduled_at": (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0).isoformat(),
            "max_cost": "5",
            "mode": "once",
        },
        headers={"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": "operational_review_changed_scope_01"},
    )
    assert response.status_code == (409 if changed == "actions" else 422), response.text
    assert ("diagnostic_read_scope_missing" if changed == "actions" else "operational_review_scope_invalid") in response.text
    fixture.adapter.asset.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()
    budget.assert_not_awaited()
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Work)) == 0


async def test_prior_definition_can_schedule_with_new_configuration_and_fresh_consent(test_client, db_session, review_fixture):
    fixture = review_fixture
    created = await create(test_client, fixture)
    assert created.status_code == 200, created.text
    original_definition = created.json()["definition"]
    previous = fixture.version
    next_version = ConfigurationVersion(
        tenant_id=previous.tenant_id,
        configuration_id=previous.configuration_id,
        revision=2,
        settings={**previous.settings, "purpose": "Updated Product demo description; unchanged review resources."},
        inherited_fields=previous.inherited_fields,
        gaps=previous.gaps,
        state=previous.state,
        hash="e" * 64,
    )
    fixture.configuration.current_revision = 2
    fixture.parent.revoked_at = datetime.now(UTC)
    db_session.add(next_version)
    await db_session.commit()
    service_path = fixture.path + "/devops"
    scope = await test_client.get(service_path + "/delegation-scope", params={"binding_id": fixture.binding.binding_id})
    assert scope.status_code == 200, scope.text
    grant = await test_client.post(
        service_path + "/delegations",
        json={
            "scope_digest": scope.json()["scope_digest"],
            "binding_id": fixture.binding.binding_id,
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        },
        headers={"If-Match": scope.headers["etag"], "Idempotency-Key": "explicit_review_consent_revision_02"},
    )
    assert grant.status_code == 200, grant.text
    response = await test_client.post(
        fixture.root + "/" + created.json()["review_id"] + "/runs",
        json={
            "configuration_revision": 2,
            "scheduled_at": (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0).isoformat(),
            "max_cost": "5",
            "mode": "once",
        },
        headers={"If-Match": '"' + next_version.hash + '"', "Idempotency-Key": "operational_review_new_configuration_01"},
    )
    assert response.status_code == 200, response.text
    assert any(
        call.kwargs.get("diagnostic_actions") == original_definition["tools"] and call.kwargs["settings"] == next_version.settings
        for call in fixture.verified_refs.call_args_list
    )
    fixture.adapter.create.assert_called_once()
    fixture.adapter.create_trigger.assert_called_once()
    retained = await db_session.get(DevopsOperationalReview, (fixture.binding.tenant_id, created.json()["review_id"]), populate_existing=True)
    assert retained.definition == original_definition and retained.configuration_revision == 1


@pytest.mark.parametrize("max_polls", ["missing", True, 0, 61])
async def test_schedule_rejects_invalid_original_poll_allocation_before_native_read_or_budget(
    test_client, db_session, review_fixture, monkeypatch, max_polls
):
    fixture = review_fixture
    created = await create(test_client, fixture)
    assert created.status_code == 200, created.text
    limits = {**fixture.version.settings["limits"]}
    if max_polls == "missing":
        del limits["max_polls"]
    else:
        limits["max_polls"] = max_polls
    fixture.version.settings = {**fixture.version.settings, "limits": limits}
    await db_session.commit()
    fixture.adapter.reset_mock()
    budget = AsyncMock()
    monkeypatch.setattr("src.l5_devops_operational_reviews.require_devops_budget", budget)
    response = await test_client.post(
        fixture.root + "/" + created.json()["review_id"] + "/runs",
        json={
            "configuration_revision": 1,
            "scheduled_at": (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0).isoformat(),
            "max_cost": "5",
            "mode": "once",
        },
        headers={"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": "operational_review_invalid_poll_allocation"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "operational_review_schedule_invalid"
    fixture.adapter.asset.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()
    budget.assert_not_awaited()
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Work)) == 0


async def test_unknown_create_is_durable_and_same_key_does_not_replay(test_client, db_session, review_fixture):
    fixture = review_fixture
    fixture.adapter.create.side_effect = TimeoutError("accepted response lost")
    first = await create(test_client, fixture)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "outcome_unknown"
    second = await create(test_client, fixture)
    assert second.json()["review_id"] == first.json()["review_id"]
    assert fixture.adapter.create.call_count == 1
    assert await db_session.scalar(select(func.count()).select_from(DevopsOperationalReview)) == 1


@pytest.mark.parametrize("readback", ["missing", "changed", "unavailable"])
async def test_definition_reconciliation_requires_current_exact_native_asset_without_replay(test_client, review_fixture, readback):
    fixture = review_fixture
    first = await create(test_client, fixture)
    assert first.status_code == 200 and first.json()["state"] == "ready"
    original = first.json()["native_asset_ref"]
    path = fixture.root + "/" + first.json()["review_id"] + "/reconcile"
    if readback == "missing":
        fixture.adapter.reconcile.return_value = None
    elif readback == "changed":
        fixture.adapter.reconcile.return_value = {**original, "version": original["version"] + 1}
    else:
        fixture.adapter.reconcile.side_effect = TimeoutError("native read unavailable")
    response = await test_client.post(path)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "outcome_unknown"
    assert response.json()["native_asset_ref"] == original
    assert response.json()["last_error"]["code"] == (
        "native_review_asset_not_found" if readback == "missing" else "operational_review_readback_unverified"
    )
    fixture.adapter.reconcile.side_effect = None
    fixture.adapter.reconcile.return_value = original
    restored = await test_client.post(path)
    assert restored.status_code == 200, restored.text
    assert restored.json()["state"] == "ready" and restored.json()["last_error"] is None
    assert restored.json()["native_asset_ref"] == original
    fixture.adapter.create.assert_called_once()
    fixture.adapter.create_trigger.assert_not_called()
