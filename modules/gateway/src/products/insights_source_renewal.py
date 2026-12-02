"""Renew only an enabled policy's selected binding under current cell authority."""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.product_onboarding.routes import fingerprint
from src.products.models import ConnectorCell, Product, ProductInsightsPolicy, ProductOperation, ProductSourceBinding
from src.products.source_routes import collection_connection_access
from src.products.verification import observe_binding
from src.products.verification_operations import run_verification
from src.shared.identity.product_scope import product_member
from src.shared.models.base import utcnow


async def renew_selected_binding(db, service, body):
    from src.products.collection_jobs import COLLECTION_KINDS, controller_cells, enabled, insights_controller
    from src.products.insights_policy import policy_allows_feed
    from src.products.routes import scoped_product

    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.id == body.cell_id,
                ConnectorCell.project_id == body.project_id,
                ConnectorCell.state == "active",
                controller_cells(service),
            )
            .limit(2)
        )
    ).all()
    if len(cells) != 1:
        raise HTTPException(404, detail={"code": "not_found"})
    cell = cells[0]
    tenant, routing_revision = cell.tenant_id, cell.routing_revision
    await enabled(db, tenant)

    async def authority(session, _actor, binding, **_options):
        try:
            await enabled(session, tenant)
        except HTTPException:
            return None
        current_cell = await session.get(ConnectorCell, (tenant, body.cell_id), populate_existing=True)
        policy = await session.get(ProductInsightsPolicy, (tenant, body.product_id, body.project_id), populate_existing=True)
        product = await session.get(Product, (tenant, body.product_id), populate_existing=True)
        if (
            current_cell is None
            or current_cell.state != "active"
            or current_cell.project_id != body.project_id
            or current_cell.routing_revision != routing_revision
            or insights_controller(current_cell) != service.agent_registry_id
            or policy is None
            or not policy.enabled
            or policy.revision != body.policy_revision
            or product is None
            or product.archived_at is not None
            or (_actor is not None and _actor.user_id != product.owner_user_id)
            or binding.tenant_id != tenant
            or binding.project_id != body.project_id
            or binding.unlinked_at is not None
            or binding.generation != body.binding_generation
            or binding.provider not in ("github", "gitlab", "jira")
            or binding.kind != COLLECTION_KINDS[binding.provider]
            or binding.status != "healthy"
            or not any(
                item.get("feed") == binding.provider
                and item.get("binding_id") == binding.id
                and item.get("binding_generation") == binding.generation
                and policy_allows_feed(policy.feeds, item)
                for item in policy.feeds
            )
        ):
            return None
        member = await product_member(session, user_id=product.owner_user_id, org_id=tenant)
        if member is None or member.id != product.owner_user_id:
            return None
        owner = service.model_copy(
            update={"account_type": "human", "user_id": member.id, "org_id": tenant, "team_id": member.team_id, "is_admin": False}
        )
        try:
            await scoped_product(session, owner, product.id, body.project_id)
        except HTTPException:
            return None
        return await collection_connection_access(session, owner, binding, product.id)

    binding = await db.get(ProductSourceBinding, (tenant, body.binding_id), populate_existing=True)
    if binding is None or await authority(db, None, binding) is None:
        raise HTTPException(404, detail={"code": "not_found"})
    product = await db.get(Product, (tenant, body.product_id))
    owner_id = product.owner_user_id
    owner = service.model_copy(update={"account_type": "human", "user_id": owner_id, "org_id": tenant, "is_admin": False})
    # One durable provider attempt series per five-minute slot, independent of
    # collector job/lease budgets. These are existing bounded verification jobs.
    now = utcnow()
    identity = {**body.model_dump(), "service": service.agent_registry_id, "routing_revision": routing_revision, "slot": int(now.timestamp()) // 300}
    key = fingerprint({"continuous_source_verification": identity})
    operation = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == tenant,
            ProductOperation.actor_id == owner_id,
            ProductOperation.operation == "verifyBinding",
            ProductOperation.key_hash == key,
        )
    )
    if operation is None:
        operation = ProductOperation(
            tenant_id=tenant,
            actor_id=owner_id,
            product_id=body.product_id,
            project_id=body.project_id,
            operation="verifyBinding",
            key_hash=key,
            request_hash=key,
            state="pending",
            request={"binding_id": binding.id, "generation": binding.generation, "continuous": identity},
            binding_id=binding.id,
            binding_generation=binding.generation,
            expected_revision=product.revision,
            expires_at=now + timedelta(minutes=5),
        )
        db.add(operation)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, detail={"code": "verification_conflict"}) from None
    return await run_verification(db, owner, operation, binding, observe_binding, authority)
