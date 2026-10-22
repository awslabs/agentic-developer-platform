"""Accessible Product prerequisites for new-acceptance tests."""

from src.products.models import Product
from src.shared.models.organization import User


async def seed_product(session, *, org_id, actor_id, product_id=None, user_id=None):
    user_id = user_id or actor_id
    if await session.get(User, user_id) is None:
        session.add(User(id=user_id, org_id=org_id, team_id="binding-team", email=f"{user_id}@example.test", cognito_sub=actor_id))
    product_id = product_id or f"product-{org_id}"
    session.add(
        Product(
            id=product_id,
            tenant_id=org_id,
            name="Test Product",
            purpose="Binding fixture",
            intended_users=["team"],
            owner_user_id=user_id,
            team_id="binding-team",
            starting_point="running_product",
            created_by=user_id,
        )
    )
    await session.flush()
