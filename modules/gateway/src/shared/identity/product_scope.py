"""Resolve current human workspace authority for Product operations."""

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.products.models import Product
from src.shared.identity import workspaces
from src.shared.models.organization import TeamMembership, User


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
