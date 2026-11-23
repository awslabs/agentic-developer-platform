"""Product membership and server-recorded execution authority for AWS sessions."""

from fastapi import HTTPException
from sqlalchemy import select

from src.agentauth.grants import AUTHORITY_GITHUB_EVENT
from src.products.models import Product, ProductProjectBinding, Project, ProjectRun
from src.shared.identity.product_scope import product_member, product_visibility_scope
from src.shared.models.vault import UserCredential


async def product_for_project(db, org_id, project_id):
    return await db.scalar(
        select(ProductProjectBinding.product_id).where(
            ProductProjectBinding.tenant_id == org_id,
            ProductProjectBinding.project_id == project_id,
            ProductProjectBinding.valid_to.is_(None),
        )
    )


async def credential_owner_access(db, credential, user_id, project_id):
    """Shared check for service adapters; their task and capability checks remain."""
    if getattr(credential, "product_id", None) is None:
        return credential.user_id == user_id
    if credential.agent_consent is not True or await product_for_project(db, credential.org_id, project_id) != credential.product_id:
        return False
    try:
        await require_product_member(db, user_id=user_id, org_id=credential.org_id, product_id=credential.product_id)
        await current_project(db, org_id=credential.org_id, product_id=credential.product_id, project_id=project_id)
    except HTTPException:
        return False
    return True


def product_session_tags(credential, project_id=None, run_id=None):
    if not getattr(credential, "product_id", None):
        return {}
    return {"product_id": credential.product_id, "tenant_id": credential.org_id, "project_id": project_id, "run_id": run_id}


def visible_product_credentials(caller, product_id):
    # A current membership row, never a token's cached primary-team pointer.
    from src.shared.models.organization import TeamMembership

    return UserCredential.product_id.in_(
        select(Product.id).where(
            Product.tenant_id == caller.org_id,
            Product.id == product_id,
            Product.archived_at.is_(None),
            Product.lifecycle_status != "retired",
            select(TeamMembership.id)
            .where(
                TeamMembership.org_id == caller.org_id,
                TeamMembership.user_id == caller.user_id,
                TeamMembership.team_id == Product.team_id,
            )
            .exists(),
        )
    ) & (UserCredential.org_id == caller.org_id)


async def require_product_member(db, *, user_id, org_id, product_id, manage=False):
    member = await product_member(db, user_id=user_id, org_id=org_id)
    query = (
        select(Product)
        .where(
            Product.id == product_id,
            Product.archived_at.is_(None),
            Product.lifecycle_status != "retired",
            product_visibility_scope(member, org_id),
        )
        .execution_options(populate_existing=True)
    )
    product = await db.scalar(query.with_for_update() if manage else query)
    if member is None or product is None:
        raise HTTPException(404, detail={"error": "not_found", "message": "Product access is unavailable."})
    if manage and product.owner_user_id != member.id:
        # A platform-admin exception is verified from current platform identity.
        from src.shared.identity.product_authority import stored_product_actor

        actor = await stored_product_actor(db, user_id=user_id, tenant_id=org_id)
        if not actor.is_admin:
            raise HTTPException(403, detail={"error": "forbidden", "message": "The product owner manages shared AWS access."})
    return member, product


async def connection_for_product(db, *, credential_id, product_id, org_id, user_id, manage=False, lock=False):
    await require_product_member(db, user_id=user_id, org_id=org_id, product_id=product_id, manage=manage)
    query = (
        select(UserCredential)
        .where(
            UserCredential.id == credential_id,
            UserCredential.org_id == org_id,
            UserCredential.product_id == product_id,
            UserCredential.service == "aws",
            UserCredential.credential_type == "aws_role",
        )
        .execution_options(populate_existing=True)
    )
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, detail={"error": "not_found", "message": "AWS connection not found."})
    return row


async def current_project(db, *, org_id, product_id, project_id=None):
    query = (
        select(ProductProjectBinding)
        .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
        .where(
            ProductProjectBinding.tenant_id == org_id,
            ProductProjectBinding.product_id == product_id,
            ProductProjectBinding.valid_to.is_(None),
            Project.archived_at.is_(None),
        )
    )
    query = query.where(ProductProjectBinding.project_id == project_id) if project_id else query.where(ProductProjectBinding.is_base.is_(True))
    relation = (await db.scalars(query)).one_or_none()
    if relation is None:
        raise HTTPException(403, detail={"error": "project_unavailable", "message": "Select an active project in this product."})
    return relation.project_id


async def worker_product_scope(db, *, grant, invocation_id):
    """The authenticated grant and immutable run attribution select the product."""
    if grant is None or not invocation_id:
        raise HTTPException(403, detail={"error": "product_run_required"})
    run = await db.get(ProjectRun, (grant.tenant_id, invocation_id), populate_existing=True)
    if run is None or run.owner_user_id != grant.authority.human_id or not _run_matches_grant(run, grant):
        raise HTTPException(403, detail={"error": "product_run_required"})
    await require_product_member(db, user_id=run.owner_user_id, org_id=run.tenant_id, product_id=run.product_id)
    await current_project(db, org_id=run.tenant_id, product_id=run.product_id, project_id=run.project_id)
    return run


def _run_matches_grant(run, grant):
    # Standalone GitHub admissions have no orchestration flow. Their protected
    # EXEC/GRANT uses the event correlation, recorded as the run's parent instead.
    # Resolve that existing representation without changing immutable attribution.
    if getattr(grant.authority, "kind", None) == AUTHORITY_GITHUB_EVENT and run.flow_id is None:
        return (
            bool(grant.flow_id)
            and run.parent_run_id == grant.flow_id == grant.authority.reference_id
            and grant.authority.org_id == grant.tenant_id == run.tenant_id
        )
    return run.flow_id == grant.flow_id
