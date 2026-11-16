"""Reconcile explicitly enabled profile sources using ordinary ingestion admission.

The configuration history records who enabled the policy. A scheduler never
chooses an identity or a source from a request: both come from that history and
current Product bindings. Existing attempts are never replayed by this loop.
"""

from datetime import timedelta

from fastapi import HTTPException, Response
from sqlalchemy import text

from src.knowledge.capability_configuration import load
from src.knowledge.product_access import require_product_access
from src.shared.models.base import utcnow
from src.shared.schemas.auth import TokenContext


def delegated_actor(tenant_id, actor_id):
    return TokenContext(
        user_id=actor_id,
        org_id=tenant_id,
        team_id="",
        department_id="",
        account_type="human",
        expires_at=utcnow() + timedelta(minutes=5),
        auth_source="knowledge-policy",
    )


async def validate_policy_actor(gateway_db, tenant_id, product_id, actor_id):
    actor = delegated_actor(tenant_id, actor_id)
    try:
        await require_product_access(gateway_db, actor, product_id, write=True, lock=True)
    except HTTPException as error:
        if error.status_code in (403, 404):
            raise HTTPException(403, "Automatic ingestion must be enabled by a current Product team member with configuration authority") from None
        raise
    return actor


async def reconcile_product(db, gateway_db, tenant_id, product_id, actor_id):
    from src.knowledge.product_source_routes import list_product_sources
    from src.knowledge.routes import register_asset
    from src.knowledge.schemas import AssetCreateRequest

    _, config = await load(db, tenant_id, product_id, lock=True)
    actor = delegated_actor(tenant_id, actor_id)
    if config.profile_sources.enabled:
        await require_product_access(gateway_db, actor, product_id, write=True)
    # Disabling this policy stops future automatic refreshes. It does not erase
    # previously ingested content or change independently registered sources.
    await db.execute(
        text("""UPDATE knowledge_assets SET refresh_enabled=false
        WHERE tenant_id=:tenant AND product_id=:product AND product_source->>'profile_managed'='true'
        AND (:disabled OR product_source->>'binding_id'=ANY(CAST(:excluded AS text[])))"""),
        {
            "tenant": tenant_id,
            "product": product_id,
            "disabled": not config.profile_sources.enabled,
            "excluded": config.profile_sources.excluded_binding_ids,
        },
    )
    await db.commit()
    if not config.profile_sources.enabled:
        return {"queued": 0, "blocked": 0}
    queued = blocked = attempted = 0
    after = None
    # Bounded work per tick. Included entries are skipped, so later ticks make
    # progress through the complete candidate collection without duplicates.
    while True:
        page = await list_product_sources(product_id, Response(), after=after, db=db, gateway_db=gateway_db, actor=actor)
        for item in page["items"]:
            if item["binding_id"] in config.profile_sources.excluded_binding_ids:
                continue
            if item["included"]:
                if item.get("profile_managed") and item["eligible"]:
                    _, current = await load(db, tenant_id, product_id, lock=True)
                    if not current.profile_sources.enabled or item["binding_id"] in current.profile_sources.excluded_binding_ids:
                        await db.commit()
                        continue
                    await db.execute(
                        text("""UPDATE knowledge_assets SET refresh_enabled=true
                        WHERE tenant_id=:tenant AND product_id=:product AND id=CAST(:asset AS uuid)
                        AND product_source->>'profile_managed'='true'"""),
                        {"tenant": tenant_id, "product": product_id, "asset": item["asset_id"]},
                    )
                    await db.commit()
                continue
            if not item["eligible"]:
                blocked += 1
                continue
            # Recheck the switch immediately before every effect, not just at
            # the start of a potentially slow provider listing.
            _, current = await load(db, tenant_id, product_id)
            if not current.profile_sources.enabled or item["binding_id"] in current.profile_sources.excluded_binding_ids:
                continue
            attempted += 1
            try:
                await register_asset(
                    AssetCreateRequest(
                        asset_type="repo",
                        source_ref=item["source_ref"],
                        display_name=item["name"],
                        scope="product",
                        product_id=product_id,
                        source_binding_id=item["binding_id"],
                        keep_updated=True,
                    ),
                    db,
                    gateway_db,
                    actor,
                    profile_managed=True,
                )
                queued += 1
            except HTTPException:
                # Registration retains an uncertain dispatch. The next tick
                # observes the existing asset instead of sending it again.
                blocked += 1
            if attempted >= 25:
                return {"queued": queued, "blocked": blocked}
        after = page.get("after")
        if not after:
            return {"queued": queued, "blocked": blocked}


async def reconcile_enabled_products(db, gateway_db):
    if not await db.scalar(text("SELECT to_regclass('product_context_configurations') IS NOT NULL")):
        return
    rows = (
        await db.execute(
            text("""SELECT tenant_id, product_id, updated_by FROM (
        SELECT DISTINCT ON (tenant_id,product_id) tenant_id,product_id,updated_by,configuration
        FROM product_context_configurations ORDER BY tenant_id,product_id,revision DESC
        ) current WHERE configuration#>>'{profile_sources,enabled}'='true'""")
        )
    ).all()
    for row in rows:
        try:
            await reconcile_product(db, gateway_db, row.tenant_id, row.product_id, row.updated_by)
        except HTTPException:
            # A revoked owner/connection cannot authorize new ingestion.
            await db.rollback()
            await gateway_db.rollback()
