"""Admit a monthly inquiry from current Product consent and retained scope proof."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
from l5_services.adapters.finops.binding import binding_readback
from l5_services.api.bindings import view_binding
from l5_services.api.configuration import view
from l5_services.configuration_readiness import assess_readiness, effective_monitoring
from l5_services.events.schedules import finops_admissions_enabled
from l5_services.events.sources import _verify_finops_schedule
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.event import semantic_key
from sqlalchemy import select

from src.auth.aws_connection_authority import verified_connection_evidence
from src.auth.l5_delegation import issue_l5_work_delegation, required_l5_work_operations
from src.auth.l5_execution_scope import require_execution_scope
from src.auth.l5_schedule_scope import schedule_product_scope, schedule_worker_id
from src.auth.product_aws_authority import credential_owner_access
from src.l5_readiness import profile_input_gaps
from src.l5_service_identity import worker_id
from src.products.l5_admission_capture import GatewayAdmissionSourceClient
from src.products.models import Product, ProductProjectBinding, Project
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.shared.models.vault import CredentialServiceDelegation, UserCredential


async def schedule_authority(backend, receipt):
    """The repair actor supplies a receipt key, never a human or provider identity.

    This uses the same adopted agent/billing proof as manual admission. The
    private executor still needs independent native qualification; enabling a
    schedule does not establish that provider prerequisite.
    """
    db, actor = backend.db, backend.actor
    denied = HTTPException(404, detail={"code": "not_found"})
    if (
        schedule_worker_id(actor) != worker_id("finops")
        or receipt.service_id != "finops"
        or receipt.event_kind != "schedule"
        or receipt.state not in {"pending", "admitted"}
        or receipt.idempotency_key != semantic_key(receipt)
    ):
        raise denied
    if not finops_admissions_enabled():
        raise HTTPException(409, detail={"code": "finops_admissions_disabled"})
    configuration = await db.get(Configuration, (receipt.tenant_id, receipt.configuration_id), populate_existing=True)
    version = await db.get(
        ConfigurationVersion,
        (
            receipt.tenant_id,
            receipt.configuration_id,
            receipt.configuration_revision,
        ),
        populate_existing=True,
    )
    if (
        configuration is None
        or version is None
        or (configuration.product_id, configuration.project_id, configuration.service_id, configuration.current_revision, configuration.handoff_state)
        != (receipt.product_id, receipt.project_id, "finops", receipt.configuration_revision, "linked")
    ):
        raise denied
    settings = version.settings
    triggers = [item for item in settings.get("triggers", []) if item.get("trigger_id") == receipt.trigger_id]
    sources = (receipt.run_input or {}).get("sources", [])
    if (
        settings.get("enabled") is not True
        or len(triggers) != 1
        or triggers[0].get("kind") != "schedule"
        or triggers[0].get("enabled") is not True
        or (receipt.run_input or {}).get("capability") != "cost_inquiry"
        or any(source not in settings.get("source_refs", []) for source in sources)
    ):
        raise HTTPException(409, detail={"code": "configuration_disabled"})
    backend._require_execution_inputs(settings, configuration)
    trigger, connection = triggers[0], settings.get("connection_ref") or {}
    binding = await db.get(Binding, (receipt.tenant_id, trigger.get("binding_id")), populate_existing=True)
    credential = await db.get(UserCredential, connection.get("record_id"), populate_existing=True)
    scope = view(configuration, version)["scope"]
    if (
        binding is None
        or credential is None
        or binding.configuration_id != configuration.configuration_id
        or (binding.product_id, binding.project_id, binding.service_id) != (receipt.product_id, receipt.project_id, "finops")
        or binding.connection_ref != connection
        or binding.scope != scope
        or not await credential_owner_access(db, credential, configuration.owner_id, receipt.project_id)
        or (credential.id, credential.org_id, credential.service, credential.credential_type, credential.aws_verified_version_id)
        != (connection.get("source_connection_id"), receipt.tenant_id, "aws", "aws_role", connection.get("record_revision"))
    ):
        raise denied
    verified_connection_evidence(credential)
    identity = {field: (credential.scopes or {}).get(field) for field in ("account_id", "role_arn")}
    identity["region"] = settings.get("region")
    record = binding_readback(binding)
    reference = binding.native_resource_ref or {}
    if (
        record is None
        or record.get("configuration_revision") != version.revision
        or binding.provider_identity != identity
        or reference.get("tenant_id") != receipt.tenant_id
        or reference.get("project_id") != receipt.project_id
        or reference.get("source_connection_id") != credential.id
        or reference.get("record_type") != "finops_agent"
    ):
        raise HTTPException(409, detail={"code": "native_unqualified"})
    readiness, gaps, _ = assess_readiness(
        settings, configuration.configuration_id, [view_binding(binding)], delegation_active=True, service_id="finops"
    )
    if readiness != "ready" or gaps:
        raise HTTPException(409, detail={"code": "configuration_disabled"})
    parents = (
        await db.scalars(
            select(CredentialServiceDelegation)
            .where(
                CredentialServiceDelegation.tenant_id == receipt.tenant_id,
                CredentialServiceDelegation.product_id == receipt.product_id,
                CredentialServiceDelegation.project_id == receipt.project_id,
                CredentialServiceDelegation.credential_id == credential.id,
                CredentialServiceDelegation.created_by == configuration.owner_id,
                CredentialServiceDelegation.service_id == worker_id("finops"),
                CredentialServiceDelegation.parent_delegation_id.is_(None),
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
            )
            .limit(2)
        )
    ).all()
    if len(parents) != 1:
        raise HTTPException(403, detail={"code": "delegation_denied"})
    parent = parents[0]
    if (
        not isinstance(parent.execution_scope, dict)
        or parent.execution_scope.get("configuration_id") != configuration.configuration_id
        or parent.binding_generation != binding.generation
        or "cost_inquiry" not in parent.capabilities
        or not set(required_l5_work_operations("finops", sources, "cost_inquiry")) <= set(parent.operations)
        or any(source not in parent.sources for source in [{**connection, "record_type": "credential"}, *sources])
        or await schedule_product_scope(db, actor, parent.id, receipt.product_id, receipt.project_id, "product:read") is None
    ):
        raise HTTPException(403, detail={"code": "delegation_denied"})
    await require_execution_scope(db, parent, check_binding=True, binding_id=binding.binding_id, binding_generation=binding.generation)
    relationship = await db.scalar(
        select(ProductProjectBinding).where(
            ProductProjectBinding.tenant_id == receipt.tenant_id,
            ProductProjectBinding.product_id == receipt.product_id,
            ProductProjectBinding.project_id == receipt.project_id,
            ProductProjectBinding.valid_to.is_(None),
        )
    )
    if relationship is None or str(relationship.relationship_revision) != configuration.relationship_revision:
        raise denied
    # The current owner grant authorizes this read; the repair caller remains a
    # service. Product edits invalidate inherited inputs even when configuration
    # and consent are otherwise unchanged. Verified L5 handoffs remain valid.
    product = await db.get(Product, (receipt.tenant_id, receipt.product_id), populate_existing=True)
    project = await db.get(Project, (receipt.tenant_id, receipt.project_id), populate_existing=True)
    if product is None or project is None or product.archived_at is not None or project.archived_at is not None:
        raise denied
    gaps = await profile_input_gaps(db, configuration, version, "finops", {"revision": product.revision, "configuration": project.configuration})
    if gaps:
        raise HTTPException(409, detail={"code": gaps[0], "gaps": gaps})
    visible = await service_visible_bindings(db, parent)
    if any(not any(source_ref_authorized(parent, item, source) for item in visible) for source in sources):
        raise denied
    verified = {
        "scope": scope,
        "service_id": "finops",
        "actor_id": parent.created_by,
        "actor_type": "service",
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "configuration_enabled": True,
        "source_refs": deepcopy(sources),
        "profile_ref": settings["profile_ref"],
        "connection_ref": connection,
        "binding_connection_ref": binding.connection_ref,
        "binding_id": binding.binding_id,
        "binding_generation": binding.generation,
        "binding_state": binding.state,
        "delegation_id": parent.id,
        "delegation_version": parent.revision,
        "delegation_active": True,
        "native_qualified": True,
        "native_agent_ref": reference,
        "native_agent_display_name": record["native_agent_display_name"],
        "provider_identity": identity,
        "billing_scope": deepcopy(record["billing_scope"]),
        "trigger": deepcopy(trigger),
        "event_id": receipt.event_id,
        "adapter_revision": "finops-native-v1",
        "limits": settings["limits"],
        "visibility": settings["visibility"],
        "classification": settings["classification"],
        "causal_origin": "schedule",
        "exclusions": settings.get("exclusions", []),
        "monitoring_policy": effective_monitoring(settings),
        "max_bytes": 6 * 1024 * 1024,
        "max_files": 1000,
    }
    _verify_finops_schedule(receipt, verified)
    # Attribution comes from the retained owner grant; the authenticated caller
    # and the run remain a service schedule throughout.
    subject = SimpleNamespace(org_id=parent.tenant_id, user_id=parent.created_by, team_id="", is_admin=False)
    child = await issue_l5_work_delegation(
        db,
        subject,
        parent,
        credential,
        binding,
        connection,
        sources,
        "cost_inquiry",
        settings["limits"]["deadline_seconds"],
        "submit",
        receipt.idempotency_key,
    )
    verified.update(delegation_id=child.id, delegation_version=child.revision)
    source_client = (
        GatewayAdmissionSourceClient(db, actor, child.id, verified, "submit", receipt.idempotency_key, service_id="finops") if sources else None
    )
    return verified, source_client
