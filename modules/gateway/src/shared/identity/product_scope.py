"""Resolve current human and explicitly delegated service Product authority."""

from datetime import UTC

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.products.models import Product
from src.shared.identity import workspaces
from src.shared.models.base import utcnow
from src.shared.models.organization import TeamMembership, User
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from src.shared.schemas.auth import TokenContext


async def product_member(db: AsyncSession, *, user_id: str, org_id: str, username: str = "", account_type: str = "human") -> User | None:
    if not user_id or not org_id or account_type != "human":
        return None
    member = await workspaces.workspace_user(db, user_id, org_id, username=username, refresh=True)
    if member is None or member.user_kind != "human" or member.is_shadow:
        return None
    return member


def owner_scope(member: User, tenant_id: str):
    memberships = select(TeamMembership.id).where(
        TeamMembership.user_id == member.id,
        TeamMembership.org_id == tenant_id,
    )
    team_access = and_(
        Product.team_id.is_not(None),
        or_(
            memberships.where(TeamMembership.team_id == Product.team_id).exists(),
            and_(~memberships.exists(), Product.team_id == member.team_id),
        ),
    )
    return and_(Product.tenant_id == tenant_id, or_(Product.owner_user_id == member.id, team_access))


async def service_product_scope(
    db: AsyncSession, actor: TokenContext, delegation_id: str | None, product_id: str, project_id: str, operation: str
) -> CredentialServiceDelegation | None:
    from src.auth.vault_service import _visible_credential_filter

    if actor.account_type != "service" or actor.auth_source != "iam" or not actor.agent_registry_id or not delegation_id:
        return None
    grant = await db.scalar(
        select(CredentialServiceDelegation).where(CredentialServiceDelegation.id == delegation_id).execution_options(populate_existing=True)
    )
    credential = (
        await db.scalar(select(UserCredential).where(UserCredential.id == grant.credential_id).execution_options(populate_existing=True))
        if grant is not None
        else None
    )
    credential_expiry = credential.expires_at if credential is not None else None
    if credential_expiry is not None and credential_expiry.tzinfo is None:
        credential_expiry = credential_expiry.replace(tzinfo=UTC)
    if (
        grant is None
        or grant.service_id != actor.agent_registry_id
        or credential is None
        or credential.org_id != grant.tenant_id
        or (credential_expiry is not None and credential_expiry <= utcnow())
        or grant.product_id != product_id
        or grant.project_id != project_id
        or grant.revoked_at is not None
        or (grant.expires_at.replace(tzinfo=UTC) if grant.expires_at.tzinfo is None else grant.expires_at) <= utcnow()
        or operation not in grant.operations
    ):
        return None
    member = await product_member(db, user_id=grant.created_by, org_id=grant.tenant_id)
    if member is None or not await db.scalar(select(Product.id).where(Product.id == product_id, owner_scope(member, grant.tenant_id))):
        return None
    owner = actor.model_copy(
        update={
            "account_type": "human",
            "user_id": member.id,
            "team_id": member.team_id,
            "org_id": grant.tenant_id,
            "is_admin": False,
        }
    )
    visible = _visible_credential_filter(owner)
    if not visible or not await db.scalar(select(UserCredential.id).where(UserCredential.id == credential.id, or_(*visible))):
        return None
    return grant
