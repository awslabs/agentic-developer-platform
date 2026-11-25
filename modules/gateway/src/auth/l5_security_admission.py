"""Revalidate Security authority inside the transaction that admits execution.

Source capture may take time. A grant or repository pin checked before capture
cannot authorize a later commit after revocation or a Product source transition.
This callback owns no commit. Captured inventory reads precede Product locks;
current authority and capture bindings are fenced before execution can commit.
"""

from datetime import UTC, datetime

from fastapi import HTTPException
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from sqlalchemy import select

from src.auth.aws_connection_authority import verified_connection_evidence
from src.auth.l5_delegation import required_l5_work_operations
from src.auth.product_aws_authority import credential_owner_access
from src.l5_service_identity import worker_id
from src.products.models import Product, ProductProjectBinding, ProductSourceBinding, Project
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.shared.identity.product_scope import current_l5_parent, owner_scope, product_member
from src.shared.models.vault import CredentialServiceDelegation, UserCredential


def _aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


def _denied():
    return HTTPException(
        409,
        detail={
            "code": "security_admission_authority_changed",
            "message": "Security authority or source changed during preparation; no run was admitted.",
        },
    )


async def require_current_security_admission(db, run):
    if run.service_id != "security":
        raise ValueError("Security admission fence requires a Security run")
    scope = (run.admission or {}).get("scope") or {}
    branch_repair = run.input.get("continuum_target") is not None and run.input.get("capability") == "vulnerability_remediation"
    if branch_repair:
        from src.products.continuum_admission_source import captured_repair_inventory

        captured_files = await captured_repair_inventory(db, run)
    if run.input.get("continuum_verification") is not None:
        from src.auth import l5_continuum_scope as continuum

        try:
            await continuum.lock_receipt(db, tenant_id=run.tenant_id, owner_id=scope.get("owner_id"), ref=run.input[continuum.CONSENT])
        except HTTPException:
            raise _denied() from None
    # Match repository repin and owner authorization lock order. In particular,
    # this callback must run BEFORE L5's Configuration admission lock.
    product = await db.get(Product, (run.tenant_id, run.product_id), with_for_update=True, populate_existing=True)
    project = await db.get(Project, (run.tenant_id, run.project_id), with_for_update=True, populate_existing=True)
    configuration = await db.get(Configuration, (run.tenant_id, run.configuration_id), with_for_update=True, populate_existing=True)
    if (
        product is None
        or project is None
        or configuration is None
        or product.archived_at is not None
        or project.archived_at is not None
        or (configuration.product_id, configuration.project_id, configuration.service_id, configuration.current_revision, configuration.owner_id)
        != (run.product_id, run.project_id, "security", run.configuration_revision, scope.get("owner_id"))
    ):
        raise _denied()
    relationship = await db.scalar(
        select(ProductProjectBinding)
        .where(
            ProductProjectBinding.tenant_id == run.tenant_id,
            ProductProjectBinding.product_id == run.product_id,
            ProductProjectBinding.project_id == run.project_id,
            ProductProjectBinding.valid_to.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        relationship is None
        or str(relationship.relationship_revision) != scope.get("relationship_revision")
        or configuration.relationship_revision != scope.get("relationship_revision")
    ):
        raise _denied()
    member = await product_member(db, user_id=scope.get("owner_id"), org_id=run.tenant_id)
    if member is None or not await db.scalar(select(Product.id).where(Product.id == run.product_id, owner_scope(member, run.tenant_id))):
        raise _denied()
    sources = run.input.get("sources") or []
    # Provider verification and repins change these rows under their own CAS.
    # Lock the selected rows until the Run/Receipt/Work transaction commits.
    (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == run.tenant_id,
                ProductSourceBinding.project_id == run.project_id,
                ProductSourceBinding.native_id.in_([source["record_id"] for source in sources]),
            )
            .order_by(ProductSourceBinding.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    connection = run.admission.get("connection_ref") or {}
    binding = await db.get(Binding, (run.tenant_id, run.binding_id), with_for_update=True, populate_existing=True)
    if (
        binding is None
        or binding.configuration_id != run.configuration_id
        or binding.service_id != "security"
        or binding.generation != run.binding_generation
        or binding.state != "ready"
        or (binding.product_id, binding.project_id, binding.scope, binding.connection_ref) != (run.product_id, run.project_id, scope, connection)
    ):
        raise _denied()
    credential = await db.get(UserCredential, connection.get("record_id"), with_for_update=True, populate_existing=True)
    if (
        credential is None
        or credential.org_id != run.tenant_id
        or not await credential_owner_access(db, credential, member.id, run.project_id)
        or credential.aws_verified_version_id != connection.get("record_revision")
    ):
        raise _denied()
    verified_connection_evidence(credential)
    grant = await db.get(CredentialServiceDelegation, run.admission.get("delegation_id"), with_for_update=True, populate_existing=True)
    deadline = _aware(run.deadline_at)
    if (
        grant is None
        or grant.revoked_at is not None
        or _aware(grant.expires_at) < deadline
        or deadline <= datetime.now(UTC)
        or (
            grant.tenant_id,
            grant.product_id,
            grant.project_id,
            grant.created_by,
            grant.service_id,
            grant.credential_id,
            grant.revision,
            grant.binding_generation,
        )
        != (
            run.tenant_id,
            run.product_id,
            run.project_id,
            member.id,
            worker_id("security"),
            credential.id,
            run.admission.get("delegation_version"),
            run.binding_generation,
        )
        or run.input.get("capability") not in grant.capabilities
        or not set(required_l5_work_operations("security", sources)).issubset(grant.operations)
        or {**connection, "record_type": "credential"} not in grant.sources
    ):
        raise _denied()
    if grant.parent_delegation_id:
        parent = await db.get(CredentialServiceDelegation, grant.parent_delegation_id, with_for_update=True, populate_existing=True)
        if parent is None or _aware(parent.expires_at) < deadline:
            raise _denied()
    if not await current_l5_parent(db, grant):
        raise _denied()
    from src.auth import l5_continuum_branch_scope as branch
    from src.auth import l5_continuum_scope as continuum

    if not continuum.matches_run(grant, run) or not branch.matches_run(grant, run):
        raise _denied()
    visible = await service_visible_bindings(db, grant)
    if any(not any(source_ref_authorized(grant, binding, source) for binding in visible) for source in sources):
        raise _denied()

    if branch_repair:
        from src.l5_continuum_task_source import require_target_repair_scope
        from src.products.continuum_admission_source import require_captured_binding

        await require_captured_binding(db, run, lock=True)
        await require_target_repair_scope(db, run, files=captured_files)
