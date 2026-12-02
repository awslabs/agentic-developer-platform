"""Saved view definitions. Source content is always read through the current map ACL."""

from datetime import UTC
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.knowledge.product_access import require_product_access
from src.knowledge.product_map import read_product_map
from src.products.models import Product, ProductArchitectureView
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db

router = APIRouter(prefix="/agent-context/products/{product_id}/architecture-views", tags=["product-context"])


class SaveView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    source_ids: list[str] = Field(min_length=1, max_length=50)

    @field_validator("source_ids")
    @classmethod
    def valid_sources(cls, value):
        if len(set(value)) != len(value) or any(str(UUID(item)) != item for item in value):
            raise ValueError("Expected unique source UUIDs")
        return sorted(value)


def document(row):
    return {
        "id": row.id,
        "product_id": row.product_id,
        "name": row.name,
        "source_ids": row.source_ids,
        "created_at": row.created_at.replace(tzinfo=UTC).isoformat(),
    }


@router.get("")
async def list_views(product_id: str, response: Response, gateway_db=Depends(get_db), actor=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    await require_product_access(gateway_db, actor, product_id, lock=True)
    rows = (
        await gateway_db.scalars(
            select(ProductArchitectureView)
            .where(
                ProductArchitectureView.tenant_id == actor.org_id,
                ProductArchitectureView.product_id == product_id,
            )
            .order_by(ProductArchitectureView.created_at, ProductArchitectureView.id)
            .limit(51)
        )
    ).all()
    return {"product_id": product_id, "items": [document(row) for row in rows[:50]], "has_more": len(rows) > 50}


@router.put("/{view_id}")
async def save_view(
    product_id: str,
    view_id: UUID,
    body: SaveView,
    response: Response,
    gateway_db=Depends(get_db),
    context_db=Depends(get_agent_context_db),
    actor=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    # Serialize bounded creation and replay on the parent before taking shared source locks.
    await require_product_access(gateway_db, actor, product_id, write=True)
    await gateway_db.scalar(select(Product).where(Product.tenant_id == actor.org_id, Product.id == product_id).with_for_update())
    access = await require_product_access(gateway_db, actor, product_id, write=True, lock=True)
    existing = await gateway_db.get(ProductArchitectureView, (actor.org_id, product_id, str(view_id)))
    if existing:
        if existing.name != body.name or existing.source_ids != body.source_ids:
            raise HTTPException(409, "This save identifier already names a different view")
        return document(existing)
    rows = (
        await gateway_db.scalars(
            select(ProductArchitectureView.id)
            .where(
                ProductArchitectureView.tenant_id == actor.org_id,
                ProductArchitectureView.product_id == product_id,
            )
            .limit(50)
        )
    ).all()
    if len(rows) >= 50:
        raise HTTPException(409, "Remove a saved architecture view before adding another")
    current = await read_product_map(context_db, gateway_db, actor, product_id)
    available = {group["source_id"] for group in current["groups"]}
    if not set(body.source_ids) <= available or not any(node["source_id"] in body.source_ids for node in current["components"]):
        raise HTTPException(409, "The selected repositories have no current architecture. Refresh the map before saving")
    row = ProductArchitectureView(
        tenant_id=actor.org_id, product_id=product_id, id=str(view_id), name=body.name, source_ids=body.source_ids, created_by=access.member_id
    )
    gateway_db.add(row)
    await gateway_db.flush()
    result = document(row)
    await gateway_db.commit()
    return result


@router.delete("/{view_id}", status_code=204)
async def delete_view(product_id: str, view_id: UUID, gateway_db=Depends(get_db), actor=Depends(get_current_user)):
    await require_product_access(gateway_db, actor, product_id, write=True, lock=True)
    row = await gateway_db.get(ProductArchitectureView, (actor.org_id, product_id, str(view_id)))
    if row is not None:
        await gateway_db.delete(row)
        await gateway_db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
