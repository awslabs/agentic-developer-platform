"""Real SQL/broker boundary for late, read-only Well-Architected recovery."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from l5_services.adapters.well_architected.generation import prepare_generation
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.base import Base as L5Base
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.run import Run
from l5_services.models.work import Work
from l5_services.run_access import RunStore
from l5_services.well_architected_recovery import request_recovery
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.internal.auth_deps import verify_internal_or_irsa
from src.l5_integration import GatewayConfigurationBackend
from src.l5_wa_recovery import reconcile_original_review
from src.products.models import ProductSourceBinding
from src.shared.models import ChannelTenantMap
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_l5_credential_session import setup_broker


@pytest.mark.asyncio
@pytest.mark.parametrize("renewed_consent", [False, True])
async def test_expired_original_start_can_read_through_broker_under_current_authority(
    test_client, db_session, test_engine, app, source_member, monkeypatch, renewed_consent
):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    grant, credential, body, _, _, assumed, identity = await setup_broker(test_client, db_session, app, source_member, monkeypatch)
    now = datetime.now(UTC)
    scope = {"tenant_id": grant.tenant_id, "product_id": grant.product_id, "project_id": grant.project_id}
    mapping = ChannelTenantMap(
        org_id=grant.tenant_id, provider="github", provider_scope_id="example-team", installation_id="17", ownership_disputed=False
    )
    db_session.add(mapping)
    await db_session.flush()
    source = {
        "tenant_id": grant.tenant_id,
        "project_id": grant.project_id,
        "source_connection_id": mapping.id,
        "record_type": "repository_commit",
        "record_id": "repo-one",
        "record_revision": "a" * 40,
    }
    source_binding = ProductSourceBinding(
        tenant_id=grant.tenant_id,
        project_id=grant.project_id,
        kind="repository",
        provider="github",
        installation_id=mapping.id,
        namespace="example-team",
        native_id="repo-one",
        desired={"source_revision": "a" * 40},
        observed={"source_revision": "a" * 40},
        status="healthy",
    )
    grant.service_id = "l5-well-architected-worker"
    grant.capabilities = ["architecture_review"]
    grant.operations = ["product:read", "source:read", "credential:session"]
    grant.sources = [*grant.sources, source]
    connection_ref = {**body["connection_ref"], "record_type": "connection"}
    profile = {
        **connection_ref,
        "record_type": "agent_profile",
        "record_id": "arn:aws:wellarchitected:us-east-1:123456789012:agent-profile/OwnedProfile",
        "record_revision": "f" * 64,
    }
    provider = {"account_id": "123456789012", "role_arn": credential.scopes["role_arn"], "region": "us-east-1"}
    config = Configuration(
        **scope,
        configuration_id="wa-config",
        service_id="well_architected",
        owner_id=source_member.user_id,
        relationship_revision="1",
        current_revision=1,
        handoff_state="linked",
    )
    version = ConfigurationVersion(
        tenant_id=grant.tenant_id,
        configuration_id=config.configuration_id,
        revision=1,
        settings={"enabled": True, "connection_ref": connection_ref, "source_refs": [source]},
        inherited_fields=[],
        gaps=[],
        state="ready",
        hash="a" * 64,
    )
    binding = Binding(
        **scope,
        binding_id="wa-binding",
        configuration_id=config.configuration_id,
        service_id="well_architected",
        scope=scope,
        revision=1,
        generation=grant.binding_generation,
        state="ready",
        ownership="adopted",
        connection_ref=connection_ref,
        connection_key="a" * 64,
        gaps=[],
        provider_identity=provider,
        native_resource_ref=profile,
        readiness=[{"snapshot_hash": profile["record_revision"]}],
    )
    run = Run(
        **scope,
        run_id=body["operation_id"],
        service_id="well_architected",
        configuration_id=config.configuration_id,
        configuration_revision=1,
        binding_id=binding.binding_id,
        trigger_id="review",
        binding_generation=binding.generation,
        input={"capability": "architecture_review", "sources": [source]},
        state="expired",
        provider_state="unknown",
        deadline_at=now - timedelta(hours=1),
        admission={
            "delegation_id": grant.id,
            "delegation_version": grant.revision,
            "binding_generation": binding.generation,
            "actor_id": source_member.user_id,
            "connection_ref": connection_ref,
            "scope": scope,
            "source_snapshots": [{"snapshot_id": "original-source", "source_ref": source}],
            "provider_identity": provider,
            "native_profile_ref": profile,
            "profile_hash": profile["record_revision"],
            "generation_model_hash": "c" * 64,
            "generation_creator": credential.scopes["role_arn"],
            "generation_scope": {"pillars": ["SECURITY"]},
            "monitoring_policy": {"poll_grace_seconds": 300},
        },
    )
    run.admission = {**run.admission, "scope": {**scope, "owner_id": source_member.user_id, "relationship_revision": "1"}}
    binding.scope = run.admission["scope"]
    run.manifest = {
        "run_id": run.run_id,
        "scope": run.admission["scope"],
        "provider_source_uri": "s3://original-bucket/original.zip",
        "archive": {"version": "original-version", "bytes": 100, "sha256": "d" * 64},
    }
    run.monitoring = request_recovery(run, now)
    work = Work(
        tenant_id=grant.tenant_id,
        work_id=body["attempt_id"],
        run_id=run.run_id,
        kind="reconcile",
        generation=1,
        step=1,
        due_at=now,
        lease_owner=body["lease_owner"],
        lease_until=now + timedelta(minutes=10),
        fence=body["lease_fence"],
    )
    attempt = WorkerAttempt(
        tenant_id=grant.tenant_id,
        attempt_id="original-attempt",
        run_id=run.run_id,
        operation="submit",
        first_work_id="original-work",
        first_fence=1,
        idempotency_token="e" * 64,
        input_hash=sha256(json.dumps(run.manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        started_at=now - timedelta(hours=3),
        status="outcome_unknown",
    )
    attempt.prepared_request = prepare_generation(run, attempt.attempt_id, now=attempt.started_at).to_record()
    db_session.add_all([source_binding, config, version, binding, run, work, attempt])
    await db_session.commit()
    actor = source_member.model_copy(
        update={
            "user_id": "iam-agent:l5-well-architected-worker",
            "agent_registry_id": grant.service_id,
            "org_id": "platform-service",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
            "credential_scopes": ["l5:credential-session"],
        }
    )

    async def verified(request: Request):
        request.state.token_context = actor

    app.dependency_overrides[verify_internal_or_irsa] = verified
    assumed.return_value = replace(assumed.return_value, region="us-east-1")
    identity.return_value = {**identity.return_value, "region": "us-east-1"}

    async def call(expected):
        await db_session.commit()
        before = assumed.call_count
        response = await test_client.post("/internal/v1/l5/credential-session", json=body)
        assert response.status_code == expected, response.text
        if expected == 200:
            policy = json.loads(assumed.call_args.kwargs["session_policy"])
            assert "wellarchitected:StartAgentRecommendationGeneration" not in policy["Statement"][0]["Action"]
            assert "wellarchitected:ListAgentRecommendationGenerations" in policy["Statement"][0]["Action"]
            assert policy["Statement"][0]["Resource"][0] == profile["record_id"]
            deadline = datetime.fromisoformat(policy["Statement"][0]["Condition"]["DateLessThan"]["aws:CurrentTime"].replace("Z", "+00:00"))
            assert deadline <= work.lease_until.replace(tzinfo=UTC)
        else:
            assert assumed.call_count == before

    if renewed_consent:
        # Reproduce a real later-day recovery: both the admitted child and its
        # original owner grant have expired; a new owner grant has identical scope.
        version.settings = {**version.settings, "region": "us-east-1", "visibility": grant.visibility, "capabilities": ["architecture_review"]}
        run.admission = {**run.admission, "configuration_hash": version.hash}
        grant.execution_scope = {
            **{
                field: getattr(grant, field)
                for field in (
                    "tenant_id",
                    "product_id",
                    "project_id",
                    "service_id",
                    "credential_id",
                    "created_by",
                    "binding_generation",
                    "visibility",
                    "operations",
                    "sources",
                    "capabilities",
                )
            },
            "provider_account_id": provider["account_id"],
            "provider_role_arn": provider["role_arn"],
            "region": provider["region"],
            "configuration_id": config.configuration_id,
            "configuration_revision": version.revision,
            "configuration_hash": version.hash,
            "binding_id": binding.binding_id,
        }
        fields = (
            "tenant_id",
            "product_id",
            "project_id",
            "service_id",
            "credential_id",
            "created_by",
            "binding_generation",
            "visibility",
            "execution_scope",
            "operations",
            "sources",
            "capabilities",
        )
        historical_parent = CredentialServiceDelegation(
            id="expired-owner",
            **{field: deepcopy(getattr(grant, field)) for field in fields},
            expires_at=now - timedelta(days=1),
            revision=1,
        )
        parent = CredentialServiceDelegation(
            id="renewed-owner",
            **{field: deepcopy(getattr(grant, field)) for field in fields},
            expires_at=now + timedelta(hours=1),
            revision=1,
        )
        unrelated_consent = CredentialServiceDelegation(
            id="current-setup-consent",
            **{field: deepcopy(getattr(grant, field)) for field in fields if field != "execution_scope"},
            execution_scope={**grant.execution_scope, "purpose": "setup"},
            expires_at=now + timedelta(hours=1),
            revision=1,
        )
        grant.parent_delegation_id = historical_parent.id
        grant.expires_at = now - timedelta(days=1)
        db_session.add_all([historical_parent, parent, unrelated_consent])
        await call(403)
        retained_admission = deepcopy(run.admission)
        run.monitoring = {**run.monitoring, "state": "recovery_blocked"}
        work.completed_at, work.lease_owner, work.lease_until = now, None, None
        await db_session.commit()
        backend = GatewayConfigurationBackend(db_session, source_member.model_copy(update={"token_use": "access"}), publish=AsyncMock())
        backend.sessions = async_sessionmaker(test_engine, expire_on_commit=False)
        store = RunStore(db_session, grant.tenant_id, run.product_id, run.project_id, "well_architected", source_member.user_id, "1")
        reason, key = "Read original review under renewed consent", "renew-original-review-001"
        # A revoked original permission and changed new scope cannot authorize it.
        for target, field, changed in (
            (historical_parent, "revoked_at", now),
            (unrelated_consent, "execution_scope", deepcopy(parent.execution_scope)),
            (parent, "execution_scope", {**parent.execution_scope, "region": "us-west-2"}),
            (parent, "operations", []),
            (grant, "sources", []),
            (binding, "generation", binding.generation + 1),
            (version, "hash", "b" * 64),
        ):
            saved = deepcopy(getattr(target, field))
            setattr(target, field, changed)
            await db_session.commit()
            with pytest.raises(HTTPException) as denied:
                await reconcile_original_review(backend, store, run, reason, key)
            assert denied.value.status_code == 403
            setattr(target, field, saved)
            await db_session.commit()
        result = await reconcile_original_review(backend, store, run, reason, key)
        assert await reconcile_original_review(backend, store, run, reason, key) == result
        await db_session.refresh(run)
        authority = run.monitoring["well_architected_recovery"]["authorization"]
        fresh = await db_session.get(CredentialServiceDelegation, authority["delegation_id"])
        assert fresh.id != grant.id and fresh.parent_delegation_id == parent.id
        assert fresh.operation_id == run.run_id and "source:pin" not in fresh.operations
        assert fresh.expires_at.replace(tzinfo=UTC) <= datetime.fromisoformat(run.monitoring["well_architected_recovery"]["expires_at"])
        assert run.admission == retained_admission and grant.expires_at.replace(tzinfo=UTC) < now
        work = await db_session.scalar(select(Work).where(Work.run_id == run.run_id, Work.completed_at.is_(None)))
        assert work.kind == "reconcile"
        work.lease_owner, work.lease_until, work.fence = "offline-worker", now + timedelta(minutes=10), 1
        body.update(
            delegation_id=fresh.id, delegation_revision=fresh.revision, attempt_id=work.work_id, lease_owner=work.lease_owner, lease_fence=work.fence
        )
        grant = fresh
        parent.revoked_at = now
        await call(403)
        parent.revoked_at = None
    else:
        # Current legacy authority still uses the same public reconcile path;
        # it needs neither renewal nor an owner execution_scope retrofit.
        run.monitoring = {**run.monitoring, "state": "recovery_blocked"}
        work.completed_at, work.lease_owner, work.lease_until = now, None, None
        await db_session.commit()
        backend = GatewayConfigurationBackend(db_session, source_member, publish=AsyncMock())
        backend.sessions = async_sessionmaker(test_engine, expire_on_commit=False)
        store = RunStore(db_session, grant.tenant_id, run.product_id, run.project_id, "well_architected", source_member.user_id, "1")
        await reconcile_original_review(backend, store, run, "Read original review", "current-original-review-001")
        assert "authorization" not in run.monitoring["well_architected_recovery"]
        work = await db_session.scalar(select(Work).where(Work.run_id == run.run_id, Work.completed_at.is_(None)))
        work.lease_owner, work.lease_until, work.fence = "offline-worker", now + timedelta(minutes=10), 1
        body.update(attempt_id=work.work_id, lease_owner=work.lease_owner, lease_fence=work.fence)

    await call(200)
    attempt.status = "prepared"
    await call(200)
    for status in ("definitive_failure", "accepted"):
        attempt.status = status
        await call(409)
    attempt.status = "outcome_unknown"
    original = deepcopy(attempt.prepared_request)
    attempt.prepared_request = {**original, "creator": "foreign"}
    await call(409)
    attempt.prepared_request = original
    work.kind = "submit"
    await call(409)
    work.kind = "reconcile"
    source_binding.status = "revoked"
    await call(409)
    source_binding.status = "healthy"
    mapping.ownership_disputed = True
    await call(409)
    mapping.ownership_disputed = False
    manifest = deepcopy(run.manifest)
    run.manifest = {**manifest, "provider_source_uri": "s3://other-bucket/changed.zip"}
    await call(409)
    run.manifest = manifest
    run.monitoring = request_recovery(run, now - timedelta(minutes=16))
    await call(409)
    run.monitoring = request_recovery(run, now)
    if renewed_consent:
        run.monitoring["well_architected_recovery"]["authorization"] = authority
    binding.generation += 1
    await call(409)
    binding.generation -= 1
    grant.revoked_at = now
    await call(403)
    grant.revoked_at = None
    await call(200)
    native = {
        "tenant_id": grant.tenant_id,
        "project_id": grant.project_id,
        "profile_arn": profile["record_id"],
        "generation_id": "original-generation",
        "name": original["name"],
    }
    run.native_job_ref = attempt.native_job_ref = native
    attempt.status = "accepted"
    work.kind = "collect"
    await call(200)
    attempt.native_job_ref = {**native, "generation_id": "foreign-generation"}
    await call(409)
