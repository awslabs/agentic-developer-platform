"""Rebind one retained review's reads to renewed, otherwise identical owner consent."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from l5_services.admission import reconcile_and_dispatch
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.binding import Binding
from l5_services.well_architected_recovery import RECOVERY_SECONDS, matches_original_attempt
from sqlalchemy import select

from src.auth.aws_connection_authority import owned_aws_connection, verified_connection_evidence
from src.auth.l5_execution_scope import require_execution_scope
from src.auth.l5_owner_delegation import _owner
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.shared.models.audit import AuditLog
from src.shared.models.vault import CredentialServiceDelegation


def _aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


def _denied():
    return HTTPException(
        403,
        detail={
            "code": "well_architected_recovery_consent_required",
            "message": "Review and renew consent for this review's unchanged configuration and binding, then reconcile the original run.",
        },
    )


async def reconcile_original_review(backend, store, run, reason, key):
    run = await store.owned(run.run_id)
    request_hash = sha256(json.dumps({"run_id": run.run_id, "reason": reason}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    previous = await store.replay("reconcile", key, request_hash)
    if previous is not None:
        return await reconcile_and_dispatch(store, backend.sessions, backend.publish, run.run_id, reason, key)
    admission = run.admission or {}
    original = await backend.db.get(CredentialServiceDelegation, admission.get("delegation_id"), populate_existing=True)
    historical_parent = (
        await backend.db.get(CredentialServiceDelegation, original.parent_delegation_id, populate_existing=True)
        if original is not None and original.parent_delegation_id
        else None
    )
    now = datetime.now(UTC)
    if (
        original is not None
        and original.revoked_at is None
        and _aware(original.expires_at) > now
        and (
            not original.parent_delegation_id
            or historical_parent is not None
            and historical_parent.revoked_at is None
            and _aware(historical_parent.expires_at) > now
        )
    ):
        # Existing current authority keeps the original broker-verified path.
        return await reconcile_and_dispatch(store, backend.sessions, backend.publish, run.run_id, reason, key, now=now)
    configuration, version = await _owner(backend, run.product_id, run.project_id, "well_architected")
    if (
        run.state not in {"expired", "cancelled"}
        and not (run.state == "collecting" and run.provider_state == "completed")
        or (run.monitoring or {}).get("state") != "recovery_blocked"
    ):
        raise HTTPException(409, detail={"code": "recovery_not_blocked"})
    binding = await backend.db.get(Binding, (run.tenant_id, run.binding_id), populate_existing=True)
    attempt = await backend.db.scalar(
        select(WorkerAttempt)
        .where(WorkerAttempt.tenant_id == run.tenant_id, WorkerAttempt.run_id == run.run_id, WorkerAttempt.operation == "submit")
        .execution_options(populate_existing=True)
    )
    if (
        original is None
        or original.revoked_at is not None
        or original.revision != admission.get("delegation_version")
        or not original.parent_delegation_id
        or not isinstance(original.execution_scope, dict)
        or original.created_by != backend.actor.user_id
        or configuration.configuration_id != run.configuration_id
        or version.revision != run.configuration_revision
        or version.hash != admission.get("configuration_hash")
        or binding is None
        or binding.state != "ready"
        or binding.gaps
        or binding.generation != run.binding_generation
        or binding.configuration_id != run.configuration_id
        or binding.native_resource_ref != admission.get("native_profile_ref")
        or binding.provider_identity != admission.get("provider_identity")
        or binding.scope != admission.get("scope")
        or binding.connection_ref != admission.get("connection_ref")
        or run.input.get("sources") != version.settings.get("source_refs")
        or not matches_original_attempt(run, attempt)
    ):
        raise _denied()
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
    )
    if (
        historical_parent is None
        or historical_parent.revoked_at is not None
        or historical_parent.parent_delegation_id is not None
        or any(getattr(original, field) != getattr(historical_parent, field) for field in fields)
    ):
        raise _denied()
    parents = (
        await backend.db.scalars(
            select(CredentialServiceDelegation)
            .where(
                CredentialServiceDelegation.tenant_id == run.tenant_id,
                CredentialServiceDelegation.product_id == run.product_id,
                CredentialServiceDelegation.project_id == run.project_id,
                CredentialServiceDelegation.service_id == "l5-well-architected-worker",
                CredentialServiceDelegation.created_by == backend.actor.user_id,
                CredentialServiceDelegation.credential_id == original.credential_id,
                CredentialServiceDelegation.parent_delegation_id.is_(None),
                CredentialServiceDelegation.operation_id.is_(None),
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > now,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    parents = [parent for parent in parents if parent.execution_scope == original.execution_scope]
    operations = ["product:read", "source:read", "credential:session"]
    if (
        len(parents) != 1
        or any(getattr(parents[0], field) != getattr(original, field) for field in fields)
        or not set(operations) <= set(parents[0].operations)
        or not set(operations) <= set(original.operations)
        or not set(operations) <= set(historical_parent.operations)
        or original.capabilities != ["architecture_review"]
        or "architecture_review" not in parents[0].capabilities
        or original.sources != [{**admission["connection_ref"], "record_type": "credential"}, *run.input["sources"]]
        or any(source not in parents[0].sources for source in original.sources)
    ):
        raise _denied()
    parent = parents[0]
    await require_execution_scope(backend.db, parent, check_binding=True, binding_id=run.binding_id, binding_generation=run.binding_generation)
    credential = await owned_aws_connection(backend.db, parent.credential_id, backend.actor.user_id, run.tenant_id, lock=True)
    verified_connection_evidence(credential)
    visible = await service_visible_bindings(backend.db, parent)
    if any(not any(source_ref_authorized(parent, item, source) for item in visible) for source in run.input["sources"]):
        raise _denied()
    expiry = min(now + timedelta(seconds=RECOVERY_SECONDS), _aware(parent.expires_at), _aware(backend.actor.expires_at))
    if expiry <= now + timedelta(minutes=1):
        raise _denied()
    grant = CredentialServiceDelegation(
        id=str(uuid5(NAMESPACE_URL, f"adp:wa-readback:{run.tenant_id}:{run.run_id}:{key}")),
        **{field: deepcopy(getattr(original, field)) for field in fields},
        parent_delegation_id=parent.id,
        operation_id=run.run_id,
        operations=operations,
        sources=deepcopy(original.sources),
        capabilities=["architecture_review"],
        expires_at=expiry,
        revision=1,
    )
    backend.db.add(grant)
    backend.db.add(
        AuditLog(
            org_id=run.tenant_id,
            actor_id=backend.actor.user_id,
            event_type="l5_well_architected_recovery_authorized",
            details={
                "run_id": run.run_id,
                "delegation_id": grant.id,
                "parent_delegation_id": parent.id,
                "original_delegation_id": original.id,
                "expires_at": expiry.isoformat(),
                "request_hash": request_hash,
            },
        )
    )
    return await reconcile_and_dispatch(
        store,
        backend.sessions,
        backend.publish,
        run.run_id,
        reason,
        key,
        now=now,
        recovery_authorization={"delegation_id": grant.id, "delegation_version": grant.revision},
    )
