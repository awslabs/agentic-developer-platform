"""Fenced owner authority and source capture for one operator-native candidate."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta

from l5_services.adapters.transform.qualification_candidate import ACTION, CandidateSelection
from l5_services.api.bindings import _intent_hash
from l5_services.api.configuration import view
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.transform_contract import TransformSettings
from sqlalchemy import select

from src.auth.aws_connection_authority import verified_connection_evidence
from src.auth.l5_execution_scope import current_execution_scope
from src.auth.product_aws_authority import credential_owner_access
from src.internal.l5_product_routes import service_actor
from src.internal.l5_transform_policy import _policy, _selection
from src.internal.service_authorization import require_service_operation
from src.l5_service_identity import worker_id
from src.l5_transform_qualification import aware, denied, installed_candidate
from src.products.models import ProductSourceSnapshot
from src.products.routes import scoped_product
from src.products.source_capture import capture_source, get_snapshot_objects
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.products.source_snapshots import SourceSnapshotRequest, store_snapshot, stored_receipt
from src.shared.identity.product_scope import service_product_scope
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential


async def verify_candidate_work(db, grant, body):
    from src.internal.l5_credential_routes import L5WorkPermit

    now = datetime.now(UTC)
    intent = await db.get(SetupIntent, (grant.tenant_id, body.operation_id), populate_existing=True)
    operation = await db.get(BindingOperation, (grant.tenant_id, body.operation_id), populate_existing=True)
    work = await db.get(SetupWork, (grant.tenant_id, body.attempt_id), populate_existing=True)
    if (
        intent is None
        or operation is None
        or work is None
        or intent.service_id != "transform"
        or grant.service_id != worker_id("transform")
        or intent.request.get("action") != ACTION
        or operation.action != ACTION
        or operation.state not in {"accepted", "running", "outcome_unknown"}
        or intent.intent_hash != _intent_hash(intent)
        or intent.actor_id != grant.created_by
        or (intent.product_id, intent.project_id) != (grant.product_id, grant.project_id)
        or intent.authorization.get("delegation_id") != grant.id
        or intent.authorization.get("delegation_revision") != grant.revision
        or grant.revision != body.delegation_revision
        or grant.parent_delegation_id is not None
        or grant.operation_id is not None
        or grant.attempt_id is not None
        or grant.lease_fence is not None
        or grant.binding_generation != intent.binding_generation
        or grant.revoked_at is not None
        or aware(grant.expires_at) <= now
        or not {"source:read", "source:pin", "credential:session"} <= set(grant.operations or [])
        or work.operation_id != intent.operation_id
        or work.generation != 1
        or work.fence != body.lease_fence
        or work.fence < 1
        or work.lease_owner != body.lease_owner
        or not body.lease_owner
        or work.lease_until is None
        or aware(work.lease_until) <= now
        or work.completed_at is not None
        or work.blocked_at is not None
        or body.connection_ref.model_dump() not in grant.sources
    ):
        raise denied("transform_candidate_authority_denied")
    config = await db.get(Configuration, (grant.tenant_id, intent.configuration_id), populate_existing=True)
    version = await db.get(
        ConfigurationVersion, (grant.tenant_id, intent.configuration_id, intent.request["configuration_revision"]), populate_existing=True
    )
    selection = CandidateSelection.model_validate(intent.request["selection"])
    deadline = datetime.fromisoformat(intent.request["deadline_at"])
    installed = await installed_candidate()
    if (
        config is None
        or version is None
        or config.current_revision != version.revision
        or version.hash != intent.request["configuration_hash"]
        or config.owner_id != grant.created_by
        or config.handoff_state != "linked"
        or version.settings.get("enabled") is not True
        or config.service_id != "transform"
        or view(config, version)["scope"] != intent.scope
        or installed["pins"] != intent.request["pins"]
        or grant.created_by not in installed["operator_ids"]
        or installed["scope"] != {"tenant_id": grant.tenant_id, "product_id": grant.product_id, "project_id": grant.project_id}
        or TransformSettings.model_validate(version.settings.get("transform")).model_dump(exclude_none=True) != intent.request["transform_settings"]
        or installed.get("transform_test_policy") != intent.request["transform_test_policy"]
        or selection.source_ref not in version.settings.get("source_refs", [])
        or selection.source_ref not in grant.sources
        or deadline.tzinfo is None
        or deadline <= now
        or not await current_execution_scope(db, grant)
    ):
        raise denied("transform_candidate_authority_denied")
    credential = await db.get(UserCredential, grant.credential_id, populate_existing=True)
    if (
        credential is None
        or not await credential_owner_access(db, credential, grant.created_by, grant.project_id)
        or credential.org_id != grant.tenant_id
        or credential.service != "aws"
        or credential.credential_type != "aws_role"
    ):
        raise denied("transform_candidate_connection_denied")
    verified_connection_evidence(credential)
    connection = {**body.connection_ref.model_dump(), "record_type": "connection"}
    identity = {
        "account_id": (credential.scopes or {}).get("account_id"),
        "role_arn": (credential.scopes or {}).get("role_arn"),
        "region": intent.request["transform_settings"]["region"],
    }
    if (
        connection != intent.request["transform_settings"]["connection_ref"]
        or connection["record_id"] != credential.id
        or connection["source_connection_id"] != credential.id
        or connection["record_revision"] != credential.aws_verified_version_id
        or identity != intent.request["provider_identity"]
        or not any(source_ref_authorized(grant, binding, selection.source_ref) for binding in await service_visible_bindings(db, grant))
    ):
        raise denied("transform_candidate_source_denied")
    _, package = _selection(version.settings, identity, intent.scope)
    expires_at = min(deadline, aware(grant.expires_at), aware(work.lease_until), datetime.fromisoformat(installed["expires_at"]))
    verified = {
        "configuration_id": config.configuration_id,
        "configuration_revision": version.revision,
        "scope": intent.scope,
        "connection_ref": connection,
        **identity,
        "authorization": intent.authorization,
        "transform_candidate": intent.request,
    }
    return L5WorkPermit(
        grant.tenant_id,
        grant.product_id,
        grant.project_id,
        grant.credential_id,
        intent.operation_id,
        work.work_id,
        work.fence,
        grant.binding_generation,
        expires_at,
        session_policy=_policy(package, identity["region"], expires_at, execute=True),
        lease_owner=work.lease_owner,
        setup_verified=verified,
        provider_identity=identity,
    )


async def candidate_source(body, request, response, db, work_authorizer):
    from src.internal.l5_credential_routes import active_grant

    actor = service_actor(request)
    require_service_operation(request, "l5:credential-session")

    async def current():
        grant = await db.get(CredentialServiceDelegation, body.delegation_id, populate_existing=True)
        if grant is None or grant.service_id != worker_id("transform"):
            raise denied("transform_candidate_source_denied")
        grant = await service_product_scope(db, actor, grant.id, grant.product_id, grant.project_id, "source:read")
        if grant is None:
            raise denied("transform_candidate_source_denied")
        await scoped_product(db, actor, grant.product_id, grant.project_id, grant.id)
        permit = await verify_candidate_work(db, grant, body)
        active_grant(grant, body, permit, minimum_remaining=timedelta(0))
        selected = permit.setup_verified["transform_candidate"]
        source = selected["selection"]["source_ref"]
        matches = [binding for binding in await service_visible_bindings(db, grant) if source_ref_authorized(grant, binding, source)]
        if len(matches) != 1:
            raise denied("transform_candidate_source_denied")
        binding = matches[0]
        return grant, binding, selected, (permit, binding.id, binding.revision, binding.generation, binding.desired, binding.observed)

    grant, binding, selected, before = await current()
    key = "transform-candidate:" + body.operation_id
    source = selected["selection"]["source_ref"]
    capture_request = SourceSnapshotRequest(
        delegation_id=grant.id,
        delegation_revision=grant.revision,
        source_ref=source,
        exclusions=selected["exclusions"],
        **selected["capture_limits"],
        retain_until=datetime.fromisoformat(selected["deadline_at"]),
    )
    objects = get_snapshot_objects()
    previous = await db.scalar(
        select(ProductSourceSnapshot).where(
            ProductSourceSnapshot.tenant_id == grant.tenant_id,
            ProductSourceSnapshot.delegation_id == grant.id,
            ProductSourceSnapshot.idempotency_key == key,
        )
    )
    if previous is None:
        mapping = await db.get(ChannelTenantMap, binding.installation_id) if binding.installation_id else None
        captured = await capture_source(binding, mapping, capture_request, objects)
        if (await current())[3] != before:
            raise denied("transform_candidate_source_changed")
        receipt, _ = await store_snapshot(db, grant, capture_request, captured, key)
        await db.commit()
    else:
        receipt = stored_receipt(previous)
    if receipt.source_ref.model_dump() != source or aware(receipt.expires_at) <= datetime.now(UTC):
        raise denied("transform_candidate_source_changed")
    content, manifest = await asyncio.gather(asyncio.to_thread(objects.get, receipt.content), asyncio.to_thread(objects.get, receipt.file_manifest))
    if (await current())[3] != before:
        raise denied("transform_candidate_source_changed")
    response.headers["Cache-Control"] = "no-store"
    return {
        "snapshot": receipt.model_dump(mode="json"),
        "content_base64": base64.b64encode(content).decode(),
        "manifest_base64": base64.b64encode(manifest).decode(),
    }


async def candidate_authority(body, request, response, db):
    from src.internal.l5_credential_routes import active_grant

    actor = service_actor(request)
    require_service_operation(request, "l5:credential-session")
    grant = await db.get(CredentialServiceDelegation, body.delegation_id, populate_existing=True)
    if grant is None or grant.service_id != worker_id("transform"):
        raise denied("transform_candidate_authority_denied")
    grant = await service_product_scope(db, actor, grant.id, grant.product_id, grant.project_id, "credential:session")
    if grant is None:
        raise denied("transform_candidate_authority_denied")
    await scoped_product(db, actor, grant.product_id, grant.project_id, grant.id)
    permit = await verify_candidate_work(db, grant, body)
    active_grant(grant, body, permit, minimum_remaining=timedelta(0))
    response.headers["Cache-Control"] = "no-store"
    return {"setup_verified": permit.setup_verified, "expires_at": permit.expires_at.isoformat()}
