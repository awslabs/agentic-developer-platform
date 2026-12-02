"""Branch preparation is immutable per key and grants only its retained commit."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy import func, select

from src.auth import l5_continuum_branch_scope as branch
from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_execution_scope import current_execution_scope
from src.l5_integration import GatewayConfigurationBackend
from src.l5_security_branch import TargetRequest, prepare
from src.products.models import ProductOperation, Project
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.shared.models.vault import ChannelTenantMap
from tests.products import test_l5_security_admission_fence as fence_fixtures

consent_fixture = fence_fixtures.consent_fixture
l5_owner = fence_fixtures.l5_owner
prepared_security = fence_fixtures.prepared_security


@pytest.fixture
async def branch_fixture(prepared_security, consent_fixture, db_session, l5_owner, monkeypatch):
    fixture = prepared_security
    configuration, version = consent_fixture["configurations"]["security"]
    source = deepcopy(fixture.run.input["sources"][0])
    selector = {**source, "record_type": "repository_branch", "record_revision": "release/current"}
    mapping = await db_session.get(ChannelTenantMap, source["source_connection_id"])
    mapping.provider_scope_id = fixture.source_binding.namespace = "123"
    version.settings = {**version.settings, "capabilities": ["vulnerability_remediation"], "continuum_branch_selector": selector}
    fixture.parent.capabilities = ["vulnerability_remediation"]
    fixture.parent.execution_scope = {
        **fixture.parent.execution_scope,
        "capabilities": ["vulnerability_remediation"],
        branch.CONSENT: {"selector": selector, "original_source_ref": source},
    }
    project = await db_session.get(Project, (l5_owner.org_id, fixture.run.project_id))
    project.configuration = {**project.configuration, "basic": {**project.configuration.get("basic", {}), "repositories": [source]}}
    await db_session.commit()
    monkeypatch.setattr("src.products.l5_branch_sources.assert_installation_owned_by", AsyncMock())
    enrollment = {
        "repository_alias": "product-repo",
        "repository": {"provider": "github", "connection_id": "installation:17", "repository_id": "27", "repository": "example/repository"},
        "base_branch": "release/current",
        "path_prefixes": [],
        "auto_merge_allowed": False,
        "repository_policy_sha256": "c" * 64,
    }
    monkeypatch.setattr("src.l5_security_remediation.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    # The repository policy has its own real Task policy tests; this suite
    # exercises target persistence and all downstream source-authority checks.
    monkeypatch.setattr("src.l5_continuum_task_source.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    resolver = AsyncMock(return_value={**source, "record_revision": "b" * 40})
    monkeypatch.setattr("src.l5_security_branch.resolve_branch", resolver)
    backend = GatewayConfigurationBackend(db_session, l5_owner, publish=AsyncMock())
    backend.admission_authority = AsyncMock(return_value=({"delegation_id": fixture.parent.id}, None))
    return SimpleNamespace(
        base=fixture,
        backend=backend,
        configuration=configuration,
        version=version,
        source=source,
        selector=selector,
        resolver=resolver,
        request=TargetRequest(configuration_revision=1, binding_id=fixture.binding.binding_id),
        product_id=fixture.run.product_id,
        project_id=fixture.run.project_id,
        owner=l5_owner,
    )


async def capture(fixture, key="continuum_target_case_0001"):
    return await prepare(fixture.backend, fixture.product_id, fixture.project_id, fixture.request, key)


async def resolve(fixture, prepared):
    return await branch.resolve(
        fixture.backend.db,
        tenant_id=fixture.owner.org_id,
        product_id=fixture.product_id,
        project_id=fixture.project_id,
        owner_id=fixture.owner.user_id,
        ref=prepared["input"]["continuum_target"],
    )


async def test_response_loss_replays_first_commit_and_new_key_resolves_fresh(branch_fixture, db_session):
    fixture = branch_fixture
    first = await capture(fixture)
    fixture.resolver.return_value = {**fixture.source, "record_revision": "d" * 40}
    assert await capture(fixture) == first
    second = await capture(fixture, "continuum_target_case_0002")
    assert first["input"]["sources"][0]["record_revision"] == "b" * 40
    assert second["input"]["sources"][0]["record_revision"] == "d" * 40
    assert fixture.resolver.await_count == 2
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == branch.OPERATION)) == 2
    await db_session.refresh(fixture.base.source_binding)
    assert fixture.base.source_binding.observed["source_revision"] == "a" * 40


async def test_overlapping_prepare_requests_return_first_persisted_commit(branch_fixture, db_session_factory):
    fixture = branch_fixture
    winner = []
    parent_id = fixture.base.parent.id

    async def overlapping_read(*args):
        fixture.resolver.side_effect = None
        fixture.resolver.return_value = {**fixture.source, "record_revision": "d" * 40}
        async with db_session_factory() as other:
            backend = GatewayConfigurationBackend(other, fixture.owner, publish=AsyncMock())
            backend.admission_authority = AsyncMock(return_value=({"delegation_id": parent_id}, None))
            concurrent = SimpleNamespace(**{**vars(fixture), "backend": backend})
            winner.append(await capture(concurrent))
        return {**fixture.source, "record_revision": "b" * 40}

    fixture.resolver.side_effect = overlapping_read
    original = await capture(fixture)
    assert original == winner[0]
    assert original["input"]["sources"][0]["record_revision"] == "d" * 40
    assert fixture.resolver.await_count == 2


async def test_existing_target_survives_later_saved_branch_selection_but_cannot_issue_new_work(branch_fixture, db_session):
    fixture = branch_fixture
    prepared = await capture(fixture)
    original = await resolve(fixture, prepared)
    fixture.configuration.current_revision = 2
    db_session.add(
        ConfigurationVersion(
            tenant_id=fixture.owner.org_id,
            configuration_id=fixture.configuration.configuration_id,
            revision=2,
            settings={**fixture.version.settings, "continuum_branch_selector": {**fixture.selector, "record_revision": "next"}},
            hash="f" * 64,
            state="ready",
            gaps=[],
            inherited_fields=[],
        )
    )
    await db_session.commit()
    assert await resolve(fixture, prepared) == original
    assert await capture(fixture) == prepared
    assert not await current_execution_scope(db_session, fixture.base.parent)
    with pytest.raises(HTTPException):
        await capture(fixture, "continuum_target_case_0002")
    assert fixture.resolver.await_count == 1


@pytest.mark.parametrize("change", ["digest", "source", "owner", "generation", "standing_pin", "project_source", "repository_unlinked"])
async def test_changed_proof_or_current_source_authority_rejects_target(branch_fixture, db_session, change):
    fixture = branch_fixture
    prepared = await capture(fixture)
    if change == "digest":
        prepared["input"]["continuum_target"]["target_sha256"] = "0" * 64
    elif change == "source":
        operation = await db_session.get(ProductOperation, (fixture.owner.org_id, prepared["target"]["target_id"]))
        operation.receipt = {**operation.receipt, "source_ref": {**fixture.source, "record_revision": "e" * 40}}
    elif change == "owner":
        fixture.configuration.owner_id = "changed-owner"
    elif change == "generation":
        fixture.base.source_binding.generation += 1
    elif change == "standing_pin":
        fixture.base.source_binding.observed = {"source_revision": "e" * 40}
    elif change == "repository_unlinked":
        fixture.base.source_binding.unlinked_at = datetime.now(UTC)
        fixture.base.source_binding.status = "unlinked"
    else:
        project = await db_session.get(Project, (fixture.owner.org_id, fixture.project_id))
        project.configuration = {**project.configuration, "basic": {"repositories": []}}
    await db_session.commit()
    with pytest.raises(HTTPException):
        await resolve(fixture, prepared)


async def test_same_key_cannot_switch_binding(branch_fixture):
    fixture = branch_fixture
    await capture(fixture)
    fixture.request = TargetRequest(configuration_revision=1, binding_id="another-binding")
    with pytest.raises(HTTPException) as error:
        await capture(fixture)
    assert error.value.detail["code"] == "idempotency_conflict"
    assert fixture.resolver.await_count == 1


async def test_source_exception_allows_only_durable_target_commit(branch_fixture, db_session):
    fixture = branch_fixture
    prepared = await capture(fixture)
    target = await resolve(fixture, prepared)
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
    assert await current_execution_scope(db_session, grant)
    bindings = await service_visible_bindings(db_session, grant)
    assert len(bindings) == 1
    assert source_ref_authorized(grant, bindings[0], target["source_ref"])
    assert not source_ref_authorized(grant, bindings[0], fixture.source)
    assert not source_ref_authorized(grant, bindings[0], {**target["source_ref"], "record_revision": "e" * 40})
    changed = deepcopy(target)
    changed["source_ref"]["record_revision"] = "e" * 40
    with pytest.raises(HTTPException):
        await issue_l5_work_delegation(
            db_session,
            fixture.owner,
            fixture.base.parent,
            fixture.base.credential,
            fixture.base.binding,
            fixture.base.run.admission["connection_ref"],
            [changed["source_ref"]],
            "vulnerability_remediation",
            600,
            "submit",
            changed["idempotency_key"],
            continuum_branch_occurrence=changed,
        )


async def test_provider_read_never_runs_before_saved_consent(branch_fixture, db_session):
    fixture = branch_fixture
    fixture.base.parent.execution_scope = {key: value for key, value in fixture.base.parent.execution_scope.items() if key != branch.CONSENT}
    await db_session.commit()
    with pytest.raises(HTTPException):
        await capture(fixture)
    fixture.resolver.assert_not_awaited()


async def test_revocation_during_provider_resolution_persists_no_target(branch_fixture, db_session):
    fixture = branch_fixture

    async def revoke(*args):
        fixture.base.parent.revoked_at = datetime.now(UTC)
        await db_session.commit()
        return {**fixture.source, "record_revision": "b" * 40}

    fixture.resolver.side_effect = revoke
    with pytest.raises(HTTPException):
        await capture(fixture)
    assert not await db_session.scalar(select(ProductOperation.id).where(ProductOperation.operation == branch.OPERATION))


async def test_detached_verification_preserves_scanned_commit_and_product_anchor(branch_fixture, db_session, test_client):
    from src.auth import l5_continuum_scope as verification
    from tests.products.test_continuum_verification_scope import child

    fixture = branch_fixture
    limits = {
        "deadline_seconds": 600,
        "max_provider_attempts": 1,
        "max_polls": 10,
        "concurrency": 1,
        "max_cost": "1.00",
        "currency": "USD",
        "policy_ref": {**fixture.source, "record_type": "policy"},
    }
    fixture.version.settings = {**fixture.version.settings, "limits": limits, "exclusions": []}
    await db_session.commit()
    prepared = await capture(fixture)
    target = await resolve(fixture, prepared)
    await db_session.refresh(fixture.base.binding)
    await db_session.refresh(fixture.base.credential)
    original, candidate = target["source_ref"], {**target["source_ref"], "record_revision": "c" * 40}
    run = fixture.base.run
    run.input = deepcopy(prepared["input"])
    run.admission = {
        **run.admission,
        "continuum_target": target,
        "exclusions": [],
        "limits": limits,
        "continuum": {"integration_ref": {"record_id": "native"}},
        "configuration_hash": fixture.version.hash,
    }
    run.state = "succeeded"
    db_session.add(run)
    fixture.base.parent.revoked_at = fixture.base.grant.revoked_at = datetime.now(UTC)
    result_id, artifact_id, task_id = str(uuid4()), "patch", "tsk_" + str(uuid4())
    plan = {
        "schema_version": "1.0",
        "task_id": task_id,
        "source_run_id": run.run_id,
        "source_result_id": result_id,
        "artifact_id": artifact_id,
        "source_ref": candidate,
        "binding_id": run.binding_id,
        "original_configuration_revision": 1,
        "idempotency_key": str(uuid4()),
        "max_scans": 1,
        "publication": {"head_revision": candidate["record_revision"], "validation_status": "passed", "provider": "github"},
    }
    ref = verification.selector(result_id, artifact_id, None, plan)
    initial = {
        "configuration_id": fixture.configuration.configuration_id,
        "configuration_revision": 1,
        "configuration_hash": fixture.version.hash,
        "source_binding_id": fixture.base.source_binding.id,
        "source_binding_generation": fixture.base.source_binding.generation,
        "plan_sha256": verification.digest(plan),
        "desired_settings": deepcopy(fixture.version.settings),
        "continuum_target": target,
    }
    selected = verification.selection(initial, plan, original, ref)
    initial[verification.CONSENT] = selected
    row = SecurityRemediation(
        tenant_id=fixture.owner.org_id,
        result_id=result_id,
        artifact_id=artifact_id,
        actor_id=fixture.owner.user_id,
        receipt={
            "task_id": task_id,
            "auto_rescan": True,
            "rescan_plan": plan,
            "publication": plan["publication"],
            "task_observation": {"state": "completed", "completion_receipt": "native-proof", "validated_commit": candidate["record_revision"]},
            "rescan_workflow": {"schema_version": "1.0", "mode": verification.MODE, "initial": initial},
        },
        updated_at=datetime.now(UTC),
    )
    db_session.add(row)
    await db_session.commit()
    assert selected["original_source_ref"] == original
    assert selected["product_source_ref"] == fixture.source
    assert (
        await verification.resolve(
            db_session,
            tenant_id=fixture.owner.org_id,
            product_id=fixture.product_id,
            project_id=fixture.project_id,
            owner_id=fixture.owner.user_id,
            ref=ref,
        )
        == selected
    )
    ex = SimpleNamespace(
        base=fixture.base,
        version=fixture.version,
        candidate=candidate,
        plan=plan,
        selected=selected,
        ref=ref,
        path=f"/v1/products/{fixture.product_id}/projects/{fixture.project_id}/services/security",
    )
    _, grant = await child(db_session, test_client, ex, fixture.owner)
    assert await current_execution_scope(db_session, grant)
    assert source_ref_authorized(grant, fixture.base.source_binding, candidate)
    assert not source_ref_authorized(grant, fixture.base.source_binding, original)
    assert fixture.base.source_binding.observed["source_revision"] == fixture.source["record_revision"]
    # A fabricated standing pin cannot inherit the original scan's branch proof.
    changed = deepcopy(row.receipt)
    changed["rescan_workflow"]["initial"][verification.CONSENT]["product_source_ref"] = original
    row.receipt = changed
    await db_session.commit()
    with pytest.raises(HTTPException):
        await verification.resolve(
            db_session,
            tenant_id=fixture.owner.org_id,
            product_id=fixture.product_id,
            project_id=fixture.project_id,
            owner_id=fixture.owner.user_id,
            ref=ref,
        )
