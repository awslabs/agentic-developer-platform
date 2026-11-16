"""Product Context configuration: shared UI, API, CLI and delegated-tool contract."""

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge import capability_configuration as configuration
from src.knowledge.product_access import require_product_access
from src.knowledge.product_sources import resolve_source
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}/configuration", tags=["product-context"])


def can_configure(access, actor):
    return access.product.archived_at is None and (
        access.product.owner_user_id == access.member_id or (actor.is_admin is True and actor.account_type == "human")
    )


async def validate_sources(document, context_db, gateway_db, tenant_id, product_id, *, previous=None, actor=None):
    seen = set()
    retained = {(source.kind, source.id) for source in previous.sources} if previous else set()
    for source in document.sources:
        key = source.kind, source.id
        if key in seen:
            raise HTTPException(422, "Duplicate Product Context source")
        seen.add(key)
        if key in retained:
            continue
        if source.kind == "binding":
            try:
                binding = await resolve_source(gateway_db, tenant_id, product_id, source.id, actor=actor)
            except HTTPException as error:
                if error.status_code in (404, 409):
                    raise HTTPException(422, "Source is not available for this Product") from None
                raise
            if binding.binding.status != "healthy":
                raise HTTPException(422, "Source is not available for this Product")
        else:
            valid = await context_db.scalar(
                text("""SELECT EXISTS (SELECT 1 FROM knowledge_assets
                    WHERE id=CAST(:id AS uuid) AND tenant_id=:tenant AND product_id=:product
                      AND status != 'removed' AND asset_type IN ('repo','url','doc'))"""),
                {"id": source.id, "tenant": tenant_id, "product": product_id},
            )
            if not valid:
                raise HTTPException(422, "Source is not available for this Product")


async def describe_current(document, revision, context_db, gateway_db, tenant_id, product_id, actor=None):
    sources = []
    for source in document.sources:
        if source.kind == "asset":
            row = (
                await context_db.execute(
                    text("""SELECT status FROM knowledge_assets
                    WHERE id=CAST(:id AS uuid) AND tenant_id=:tenant AND product_id=:product"""),
                    {"id": source.id, "tenant": tenant_id, "product": product_id},
                )
            ).first()
            state = "available" if row and row.status != "removed" else "read_invalidated"
        else:
            try:
                await resolve_source(gateway_db, tenant_id, product_id, source.id, actor=actor)
                state = "available"
            except HTTPException:
                state = "connection_unavailable"
        sources.append({"kind": source.kind, "id": source.id, "state": state})
    return {
        **configuration.describe(document, revision, availability=configuration.engine_availability(document.engines)),
        "source_availability": sources,
        "coverage": "partial" if any(source["state"] != "available" for source in sources) else "complete",
    }


@router.get("")
async def get_configuration(
    product_id: str,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    access = await require_product_access(gateway_db, actor, product_id)
    revision, document = await configuration.load(context_db, actor.org_id, product_id)
    response.headers["Cache-Control"] = "no-store"
    view = await describe_current(document, revision, context_db, gateway_db, actor.org_id, product_id, actor=actor)
    return {"product_id": product_id, **view, "can_configure": can_configure(access, actor)}


@router.put("")
async def put_configuration(
    product_id: str,
    body: configuration.ConfigurationUpdate,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    access = await require_product_access(gateway_db, actor, product_id, write=True, lock=True)
    if not can_configure(access, actor):
        raise HTTPException(403, "Only a Product owner or platform administrator can configure Product Context")
    previous = await configuration.require_expected_revision(context_db, actor.org_id, product_id, body.expected_revision)
    document = configuration.Configuration.model_validate(body.model_dump(exclude={"expected_revision"}))
    await validate_sources(document, context_db, gateway_db, actor.org_id, product_id, previous=previous, actor=actor)
    from src.knowledge.profile_source_sync import reconcile_product, validate_policy_actor

    if document.profile_sources.enabled:
        await validate_policy_actor(gateway_db, actor.org_id, product_id, access.member_id)
    revision, document = await configuration.save(context_db, actor.org_id, product_id, access.member_id, body)

    if document.profile_sources.enabled or previous.profile_sources.enabled:
        await reconcile_product(context_db, gateway_db, actor.org_id, product_id, access.member_id)
    response.headers["Cache-Control"] = "no-store"
    view = await describe_current(document, revision, context_db, gateway_db, actor.org_id, product_id, actor=actor)
    return {"product_id": product_id, **view, "can_configure": True}
