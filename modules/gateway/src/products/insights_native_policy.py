"""Current owner-selected ADP feeds authorize only the project's collection controller.

Native Product data does not require an unrelated repository credential grant.
The durable Insights policy is the authority; every page and admission rechecks it.
"""

import re

from fastapi import HTTPException
from sqlalchemy import select

from src.products.models import ConnectorCell, ProductInsightsPolicy, ProductProjectBinding
from src.products.routes import scoped_product

SOURCES = frozenset({"adp.delivery", "adp.usage"})
REFERENCE = re.compile(r"insights-policy:([A-Za-z0-9_-]{1,36}):([1-9][0-9]*)\Z")


def native_sources(policy):
    return (
        {feed["mode"] for feed in policy.feeds if feed.get("feed") == "adp" and feed.get("mode") in SOURCES} if policy and policy.enabled else set()
    )


def policy_reference(policy, cell):
    return f"insights-policy:{cell.id}:{policy.revision}"


async def native_read_access(db, actor, product_id, project_id, source):
    if source not in SOURCES or actor.account_type != "human":
        return False
    try:
        _, product, _ = await scoped_product(db, actor, product_id, project_id)
    except HTTPException:
        return False
    policy = await db.get(ProductInsightsPolicy, (actor.org_id, product_id, project_id), populate_existing=True)
    return product.archived_at is None and product.lifecycle_status != "retired" and source in native_sources(policy)


async def native_policy_scope(db, actor, reference, product_id, project_id, source):
    from src.products.collection_jobs import controller_cells, enabled
    from src.products.models import Product
    from src.shared.identity.product_scope import product_member

    denied = HTTPException(403, "access denied")
    match = REFERENCE.fullmatch(reference or "")
    if not match or source not in SOURCES or actor.account_type != "service":
        raise denied
    cells = list(
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.id == match[1],
                ConnectorCell.project_id == project_id,
                ConnectorCell.state == "active",
                controller_cells(actor),
            )
            .execution_options(populate_existing=True)
            .limit(2)
        )
    )
    if len(cells) != 1:
        raise denied
    cell = cells[0]
    await enabled(db, cell.tenant_id)
    policy = await db.get(ProductInsightsPolicy, (cell.tenant_id, product_id, project_id), populate_existing=True)
    product = await db.get(Product, (cell.tenant_id, product_id), populate_existing=True)
    if (
        source not in native_sources(policy)
        or policy.revision != int(match[2])
        or product is None
        or product.archived_at is not None
        or product.lifecycle_status == "retired"
    ):
        raise denied
    member = await product_member(db, user_id=product.owner_user_id, org_id=cell.tenant_id)
    if member is None or member.id != product.owner_user_id:
        raise denied
    owner = actor.model_copy(
        update={"account_type": "human", "user_id": member.id, "org_id": cell.tenant_id, "team_id": member.team_id, "is_admin": False}
    )
    try:
        await scoped_product(db, owner, product_id, project_id)
    except HTTPException:
        raise denied from None
    relation = await db.scalar(
        select(ProductProjectBinding)
        .where(
            ProductProjectBinding.tenant_id == cell.tenant_id,
            ProductProjectBinding.product_id == product_id,
            ProductProjectBinding.project_id == project_id,
            ProductProjectBinding.valid_to.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if relation is None:
        raise denied
    return (
        reference,
        cell.tenant_id,
        policy.revision,
        cell.routing_revision,
        (actor.agent_registry_id, product.owner_user_id),
        (source,),
        relation.id,
        relation.relationship_revision,
    )
