"""Product-level Profile API; project-scoped execution contracts remain intact."""

import asyncio
import logging

from asyncpg import PostgresError
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from src.auth.dependencies import get_current_user
from src.knowledge.product_access import require_product_access
from src.products.models import ProductProjectBinding
from src.products.routes import ProductPatch, require_profile_admission, update_product
from src.products.shared_profile import shared_profile
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db

router = APIRouter(prefix="/v1/products", tags=["products"])
logger = logging.getLogger(__name__)


async def base_project(db, product):
    return await db.scalar(
        select(ProductProjectBinding.project_id).where(
            ProductProjectBinding.tenant_id == product.tenant_id,
            ProductProjectBinding.product_id == product.id,
            ProductProjectBinding.valid_to.is_(None),
            ProductProjectBinding.is_base.is_(True),
        )
    )


@router.get("/{product_id}/profile", operation_id="getSharedProductProfile", dependencies=[Depends(require_profile_admission)])
async def get_shared_profile(
    product_id: str, response: Response, db=Depends(get_db), actor=Depends(get_current_user), knowledge_db=Depends(get_agent_context_db)
):
    access = await require_product_access(db, actor, product_id)
    knowledge_count = None
    try:
        async with asyncio.timeout(3):
            knowledge_count = await knowledge_db.scalar(
                text("SELECT count(*) FROM knowledge_assets WHERE tenant_id = :tenant AND product_id = :product AND status != 'removed'"),
                {"tenant": access.product.tenant_id, "product": product_id},
            )
    except (SQLAlchemyError, PostgresError, TimeoutError, OSError):
        # Knowledge is a separate store. An outage must not erase saved Profile configuration.
        # Connection failures such as an uninstalled database can escape SQLAlchemy unwrapped.
        logger.warning("Product Profile knowledge count unavailable")
    result = await shared_profile(db, actor, access.product, knowledge_count=knowledge_count)
    result["base_project_id"] = await base_project(db, access.product)
    result["can_edit"] = access.product.archived_at is None
    result["knowledge_count"] = knowledge_count
    response.headers["Cache-Control"] = "no-store"
    return result


@router.patch("/{product_id}/profile", operation_id="updateSharedProductProfile", dependencies=[Depends(require_profile_admission)])
async def patch_shared_profile(
    product_id: str,
    patch: ProductPatch,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db=Depends(get_db),
    actor=Depends(get_current_user),
):
    access = await require_product_access(db, actor, product_id)
    project_id = await base_project(db, access.product)
    # Reuse compare-and-swap, idempotency receipts and product-wide change history.
    return await update_product(product_id, project_id, patch, response, idempotency_key, expected_revision, db, actor)


@router.get(
    "/{product_id}/profile/repositories/{repository_id}/environments",
    operation_id="discoverProductRepositoryEnvironments",
    dependencies=[Depends(require_profile_admission)],
)
async def repository_environments(
    product_id: str, repository_id: str, response: Response, page: int = Query(1, ge=1, le=1000), db=Depends(get_db), actor=Depends(get_current_user)
):
    from src.products.environment_discovery import discover
    from src.products.models import ProductSourceBinding
    from src.products.shared_profile import catalogue
    from src.products.source_routes import connection_access
    from src.shared.services.secrets_manager import SecretsManagerHelper

    access = await require_product_access(db, actor, product_id)
    resources = await catalogue(db, actor, access.product)
    repo = next(
        (row for row in resources if row["id"] == repository_id and row["kind"] == "repository" and row["provider"] in ("github", "gitlab")), None
    )
    if repo is None or not repo["bindings"]:
        raise HTTPException(404, detail={"code": "not_found"})
    binding = await db.get(ProductSourceBinding, (actor.org_id, repo["bindings"][0]["id"]))
    connection = await connection_access(db, actor, binding) if binding else None
    if connection is None:
        raise HTTPException(404, detail={"code": "not_found"})
    before = (binding.generation, binding.revision, binding.native_id, binding.namespace, binding.installation_id, binding.credential_id)
    authority = (getattr(connection, "revision", None), getattr(connection, "provider_scope_id", None), getattr(connection, "installation_id", None))
    items, cursor = await discover(db, actor, binding, connection, SecretsManagerHelper(), page)
    # Recheck Product and source access after the provider request.
    access = await require_product_access(db, actor, product_id)
    current = await catalogue(db, actor, access.product)
    if not any(row["id"] == repository_id and any(b["id"] == binding.id for b in row["bindings"]) for row in current):
        raise HTTPException(404, detail={"code": "not_found"})
    await db.refresh(binding)
    refreshed = await connection_access(db, actor, binding, refresh=True)
    if (
        refreshed is None
        or before != (binding.generation, binding.revision, binding.native_id, binding.namespace, binding.installation_id, binding.credential_id)
        or authority
        != (getattr(refreshed, "revision", None), getattr(refreshed, "provider_scope_id", None), getattr(refreshed, "installation_id", None))
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    response.headers["Cache-Control"] = "no-store"
    return {
        "schema_version": "repository-environments/1.0",
        "repository_id": repository_id,
        "provider": binding.provider,
        "items": items,
        "next_cursor": cursor,
    }
