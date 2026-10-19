"""Minimal Product create and scoped profile reads."""

import base64
import binascii
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, Project
from src.shared.database import get_db
from src.shared.identity.product_scope import owner_scope, product_member
from src.shared.models.base import new_uuid, utcnow
from src.shared.schemas.auth import TokenContext


class ProductRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                fields = [{"field": ".".join(map(str, issue["loc"])), "reason": issue["type"]} for issue in error.errors()]
                return JSONResponse(status_code=422, content={"detail": {"code": "validation_error", "fields": fields}})

        return validate


router = APIRouter(prefix="/v1/products", tags=["products"], route_class=ProductRoute)
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


class ProjectSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["create"]


class CreateProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    purpose: str = Field(min_length=1, max_length=10000)
    intended_users: list[str] = Field(min_length=1, max_length=100)
    starting_point: Literal["idea"]
    project: ProjectSelection

    @field_validator("intended_users")
    @classmethod
    def check_users(cls, users: list[str]) -> list[str]:
        stripped = [user.strip() for user in users]
        if any(not user or len(user) > 200 for user in stripped) or len(stripped) != len(set(stripped)):
            raise ValueError("intended_users must contain distinct nonblank names of at most 200 characters")
        return stripped


async def current_owner(db: AsyncSession, actor: TokenContext):
    member = await product_member(
        db,
        user_id=actor.user_id,
        org_id=actor.org_id,
        username=actor.cognito_username,
        account_type=actor.account_type,
    )
    if member is None:
        raise HTTPException(403, detail={"code": "access_denied"})
    return member


def profile(product: Product, project: Project) -> dict:
    return {
        "schema_version": "1.0",
        "tenant_id": product.tenant_id,
        "product_id": product.id,
        "project_id": project.id,
        "revision": product.revision,
        "product": {
            "name": product.name,
            "purpose": product.purpose,
            "intended_users": product.intended_users,
            "owner_ref": {"kind": "user", "id": product.owner_user_id},
            "starting_point": product.starting_point,
            "lifecycle_status": product.lifecycle_status,
        },
        "project": {
            "id": project.id,
            "tenant_id": project.tenant_id,
            "name": project.name,
            "owner_user_id": project.owner_user_id,
            "state": project.state,
        },
        "configuration": project.configuration,
        "provenance": project.provenance,
        "progress": {
            "rule_version": "profile-1",
            "completed": 0,
            "applicable": 1,
            "percentage": 0,
            "maturity": "saved",
            "checks": [],
            "next_steps": [],
        },
        "context_status": "unavailable",
    }


@router.post("", status_code=201, operation_id="createProduct")
async def create_product(
    request: CreateProduct,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member = await current_owner(db, actor)
    if idempotency_key is None or not KEY_PATTERN.fullmatch(idempotency_key):
        raise HTTPException(422, detail={"code": "validation_error", "field": "Idempotency-Key"})
    body = request.model_dump(mode="json")
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
    operation_query = select(ProductOperation).where(
        ProductOperation.tenant_id == actor.org_id,
        ProductOperation.actor_id == member.id,
        ProductOperation.operation == "createProduct",
        ProductOperation.key_hash == key_hash,
    )

    async def replay(existing: ProductOperation):
        if existing.request_hash != digest:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        pair = await db.execute(
            select(Product, Project).where(
                owner_scope(member, actor.org_id),
                Product.id == existing.product_id,
                Project.tenant_id == actor.org_id,
                Project.id == existing.project_id,
            )
        )
        found = pair.first()
        if found is None:
            raise HTTPException(404, detail={"code": "not_found"})
        response.headers["Location"] = f"/api/v1/products/{found[0].id}/projects/{found[1].id}"
        response.headers["Profile-Revision"] = str(found[0].revision)
        response.headers["Cache-Control"] = "no-store"
        return profile(*found)

    existing = await db.scalar(operation_query)
    if existing is not None:
        return await replay(existing)

    now = utcnow()
    product = Product(
        id=new_uuid(),
        tenant_id=actor.org_id,
        name=request.name,
        purpose=request.purpose,
        intended_users=request.intended_users,
        owner_user_id=member.id,
        created_by=member.id,
        starting_point=request.starting_point,
    )
    project = Project(id=new_uuid(), tenant_id=actor.org_id, name=request.name, owner_user_id=member.id)
    binding = ProductProjectBinding(
        id=new_uuid(),
        tenant_id=actor.org_id,
        product_id=product.id,
        project_id=project.id,
        valid_from=now,
        recorded_at=now,
        provenance={"actor_id": member.id, "source": "direct_input"},
    )
    operation = ProductOperation(
        id=new_uuid(),
        tenant_id=actor.org_id,
        actor_id=member.id,
        operation="createProduct",
        key_hash=key_hash,
        request_hash=digest,
        request=body,
        product_id=product.id,
        project_id=project.id,
        expires_at=now + timedelta(days=1),
    )
    change = ProductChange(
        tenant_id=actor.org_id,
        product_id=product.id,
        project_id=project.id,
        revision=1,
        actor_id=member.id,
        operation_id=operation.id,
        changed_paths=["/product", "/project"],
        snapshot=body,
        relationship_versions=[
            {
                "binding_id": binding.id,
                "product_id": product.id,
                "project_id": project.id,
                "valid_from": now.isoformat(),
                "mapping_version": binding.mapping_version,
            }
        ],
    )
    operation.receipt = {"product_id": product.id, "project_id": project.id, "revision": 1}
    try:
        db.add_all([product, project, binding, operation, change])
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(operation_query)
        if existing is None:
            raise
        return await replay(existing)
    return await replay(operation)


@router.get("/{product_id}/projects/{project_id}", operation_id="getProfile")
async def get_profile(
    product_id: str, project_id: str, response: Response, db: AsyncSession = Depends(get_db), actor: TokenContext = Depends(get_current_user)
):
    try:
        member = await current_owner(db, actor)
    except HTTPException:
        raise HTTPException(404, detail={"code": "not_found"}) from None
    row = await db.execute(
        select(Product, Project)
        .join(
            ProductProjectBinding,
            (ProductProjectBinding.tenant_id == Product.tenant_id)
            & (ProductProjectBinding.product_id == Product.id)
            & (ProductProjectBinding.valid_to.is_(None)),
        )
        .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
        .where(owner_scope(member, actor.org_id), Product.id == product_id, Project.id == project_id)
    )
    found = row.first()
    if found is None:
        raise HTTPException(404, detail={"code": "not_found"})
    response.headers["Profile-Revision"] = str(found[0].revision)
    response.headers["Cache-Control"] = "no-store"
    return profile(*found)


@router.get("", operation_id="listProducts")
async def list_products(
    response: Response,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member = await current_owner(db, actor)
    binding = exists().where(
        ProductProjectBinding.tenant_id == Product.tenant_id,
        ProductProjectBinding.product_id == Product.id,
        ProductProjectBinding.valid_to.is_(None),
    )
    query = select(Product).where(owner_scope(member, actor.org_id), binding)
    if cursor is not None:
        try:
            timestamp, product_id = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
            created_at = datetime.fromisoformat(timestamp)
            if not created_at.tzinfo or not re.fullmatch(r"[0-9a-f-]{36}", product_id):
                raise ValueError("invalid cursor")
        except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
            raise HTTPException(400, detail={"code": "invalid_cursor"}) from None
        query = query.where(or_(Product.created_at > created_at, and_(Product.created_at == created_at, Product.id > product_id)))
    products = (await db.scalars(query.order_by(Product.created_at, Product.id).limit(limit + 1))).all()
    visible = products[:limit]
    project_ids = (
        (
            await db.execute(
                select(ProductProjectBinding.product_id, ProductProjectBinding.project_id).where(
                    ProductProjectBinding.tenant_id == actor.org_id,
                    ProductProjectBinding.product_id.in_([product.id for product in visible]),
                    ProductProjectBinding.valid_to.is_(None),
                )
            )
        ).all()
        if visible
        else []
    )
    by_product: dict[str, list[str]] = {product.id: [] for product in visible}
    for product_id, project_id in project_ids:
        by_product[product_id].append(project_id)
    next_cursor = None
    if len(products) > limit:
        last = visible[-1]
        created_at = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=UTC)
        next_cursor = base64.urlsafe_b64encode(json.dumps([created_at.isoformat(), last.id]).encode()).decode()
    response.headers["Cache-Control"] = "no-store"
    return {
        "items": [
            {
                "id": product.id,
                "name": product.name,
                "revision": product.revision,
                "lifecycle_status": product.lifecycle_status,
                "project_ids": by_product[product.id],
            }
            for product in visible
        ],
        "next_cursor": next_cursor,
    }
