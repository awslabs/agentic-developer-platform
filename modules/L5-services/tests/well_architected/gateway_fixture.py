"""Persist the Product authority required by offline Well-Architected admission."""

from datetime import UTC, datetime, timedelta

from src.products.models import Product, ProductProjectBinding, Project
from src.shared.models.base import Base
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, Team, TeamMembership, User
from src.shared.schemas.auth import TokenContext


async def product_actor(engine, sessions, scope, *, user_id):
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        session.add_all([
            Organization(id=scope["tenant_id"], name="Well-Architected fixture", created_via="operator"),
            Team(id="team-example", org_id=scope["tenant_id"], department_id="department-example",
                 name="Architecture team"),
            User(id=user_id, org_id=scope["tenant_id"], team_id="team-example", email="owner@example.test"),
            TenantMembership(user_id=user_id, tenant_id=scope["tenant_id"], is_active=True),
            TeamMembership(user_id=user_id, team_id="team-example", org_id=scope["tenant_id"]),
            Product(tenant_id=scope["tenant_id"], id=scope["product_id"], name="Architecture product",
                    purpose="Offline admission fixture", intended_users=["Architecture team"],
                    owner_user_id=user_id, team_id="team-example", starting_point="idea", created_by=user_id),
            Project(tenant_id=scope["tenant_id"], id=scope["project_id"], name="Architecture project",
                    owner_user_id=user_id, configuration={"selected_capabilities": [
                        {"capability": "well_architected", "ownership_mode": "managed"}]}),
        ])
        await session.flush()
        session.add(ProductProjectBinding(tenant_id=scope["tenant_id"], product_id=scope["product_id"],
                    project_id=scope["project_id"], is_base=True, provenance={}))
        await session.commit()
    return TokenContext(user_id=user_id, org_id=scope["tenant_id"], team_id="team-example",
                        department_id="department-example", account_type="human", is_admin=False,
                        cognito_username="", expires_at=datetime.now(UTC) + timedelta(hours=1))


def profile_ref(scope):
    return {"tenant_id": scope["tenant_id"], "project_id": scope["project_id"],
            "source_connection_id": "adp.profile", "record_type": "product",
            "record_id": scope["product_id"], "record_revision": "1"}
