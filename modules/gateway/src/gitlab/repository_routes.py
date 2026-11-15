"""One Product action: create in native GitLab and save the verified source."""

from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from src.auth.dependencies import get_current_user
from src.gitlab import homes, managed_source
from src.gitlab.home_routes import can_create_repository
from src.gitlab.repository_creation import create_or_reconcile
from src.product_onboarding.routes import fingerprint, headers, preconditions
from src.products.models import Product, ProductChange, ProductOperation, ProductSourceBinding
from src.products.routes import profile, require_profile_admission, scoped_product, scoped_snapshots
from src.products.shared_profile_routes import base_project
from src.products.source_routes import binding_view
from src.products.verification_operations import _aware
from src.shared.database import get_db
from src.shared.models.base import utcnow

router = APIRouter(prefix="/v1/products", tags=["products"])


class RepositoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?$")


async def authority(db, actor, product_id):
    product, member = await homes.scoped_product(db, actor, product_id)
    project_id = await base_project(db, product)
    if not project_id or not await can_create_repository(db, product, member):
        raise HTTPException(403, detail={"code": "gitlab_repository_creation_not_allowed"})
    connection = await managed_source.resolve(db, actor, product_id, project_id=project_id)
    if connection is None:
        raise HTTPException(409, detail={"code": "gitlab_home_not_ready"})
    return product, member, project_id, connection


def home_identity(connection):
    return {
        "instance_url": connection.instance_url,
        "group_id": connection.group_id,
        "full_path": connection.full_path,
        "subject": connection.subject,
        "native_user_id": connection.native_user_id,
    }


async def completed(db, operation, response, revision):
    binding = await db.get(ProductSourceBinding, (operation.tenant_id, operation.binding_id), populate_existing=True)
    if binding is None or binding.unlinked_at is not None:
        raise HTTPException(409, detail={"code": "binding_conflict"})
    headers(response, revision)
    response.status_code = 200
    return binding_view(binding, True)


@router.post(
    "/{product_id}/gitlab/repositories",
    status_code=201,
    operation_id="createProductGitlabRepository",
    dependencies=[Depends(require_profile_admission)],
)
async def create_repository(
    product_id: str,
    body: RepositoryCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db=Depends(get_db),
    actor=Depends(get_current_user),
):
    preconditions(idempotency_key, expected_revision)
    product, member, project_id, connection = await authority(db, actor, product_id)
    key_hash = fingerprint({"key": idempotency_key})
    request_hash = fingerprint({"product_id": product_id, "name": body.name, "expected_revision": expected_revision})
    query = select(ProductOperation).where(
        ProductOperation.tenant_id == actor.org_id,
        ProductOperation.actor_id == member.id,
        ProductOperation.operation == "createGitlabRepository",
        ProductOperation.key_hash == key_hash,
    )
    operation = await db.scalar(query)
    if operation is None:
        if product.revision != expected_revision:
            raise HTTPException(412, detail={"code": "stale_revision"})
        operation = ProductOperation(
            tenant_id=actor.org_id,
            actor_id=member.id,
            product_id=product_id,
            project_id=project_id,
            operation="createGitlabRepository",
            key_hash=key_hash,
            request_hash=request_hash,
            state="pending",
            request={"name": body.name, "home": home_identity(connection)},
            expires_at=utcnow() + timedelta(days=7),
        )
        db.add(operation)
        # Commit intent before any provider effect; every retry uses this marker.
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            await db.refresh(product)
            operation = await db.scalar(query)
            if operation is None:
                raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
    if operation.request_hash != request_hash:
        raise HTTPException(409, detail={"code": "idempotency_conflict"})
    if operation.project_id != project_id or operation.request["home"] != home_identity(connection):
        raise HTTPException(409, detail={"code": "gitlab_home_changed"})
    if operation.state == "succeeded":
        return await completed(db, operation, response, product.revision)
    if _aware(operation.expires_at) <= utcnow():
        raise HTTPException(410, detail={"code": "operation_expired"})
    repository = await create_or_reconcile(connection, body.name, operation.id)

    # Re-check live membership and Base mapping after the external request.
    product, member, current_project, current_connection = await authority(db, actor, product_id)
    if current_project != project_id or home_identity(current_connection) != operation.request["home"]:
        raise HTTPException(409, detail={"code": "gitlab_home_changed"})
    operation = await db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if operation.state == "succeeded":
        return await completed(db, operation, response, product.revision)
    _, product, project = await scoped_product(db, actor, product_id, project_id)
    now = utcnow()
    revision = product.revision
    applied = await db.execute(
        update(Product)
        .where(Product.tenant_id == actor.org_id, Product.id == product_id, Product.revision == revision, Product.archived_at.is_(None))
        .values(revision=revision + 1, updated_at=now)
    )
    if applied.rowcount != 1:
        # A retry reconciles the exact provider effect; it does not create again.
        raise HTTPException(409, detail={"code": "product_changed_retry"})
    await db.refresh(product)
    desired = {
        "provider": "gitlab",
        "kind": "repository",
        "namespace": str(connection.group_id),
        "native_id": str(repository["id"]),
        "connection_ref": {"kind": "managed_gitlab", "id": product_id},
        "display_name": repository["path_with_namespace"],
    }
    binding = await db.scalar(
        select(ProductSourceBinding).where(
            ProductSourceBinding.tenant_id == actor.org_id,
            ProductSourceBinding.project_id == project_id,
            ProductSourceBinding.provider == "gitlab",
            ProductSourceBinding.kind == "repository",
            ProductSourceBinding.namespace == desired["namespace"],
            ProductSourceBinding.native_id == desired["native_id"],
            ProductSourceBinding.unlinked_at.is_(None),
        )
    )
    if binding is None:
        binding = ProductSourceBinding(
            tenant_id=actor.org_id,
            project_id=project_id,
            managed_gitlab_product_id=product_id,
            provider="gitlab",
            kind="repository",
            namespace=desired["namespace"],
            native_id=desired["native_id"],
            desired=desired,
            revision=product.revision,
        )
    elif binding.managed_gitlab_product_id != product_id:
        raise HTTPException(409, detail={"code": "binding_conflict"})
    # A user may have linked the just-created repository while an interrupted
    # request was pending. Finish that binding instead of inserting a duplicate.
    binding.status = "healthy"
    binding.observed = {
        "observed_at": now.isoformat(),
        "stale_after": (now + timedelta(minutes=15)).isoformat(),
        "source_revision": "observation-sha256:" + fingerprint(repository),
        "namespace": desired["namespace"],
        "native_id": desired["native_id"],
        "managed_home_revision": current_connection.revision,
    }
    db.add(binding)
    await db.flush()
    operation.binding_id = binding.id
    operation.provider_operation_id = desired["native_id"]
    operation.receipt = {"binding_id": binding.id}
    operation.state = "succeeded"
    operation.completed_at = operation.updated_at = now
    db.add(
        ProductChange(
            tenant_id=actor.org_id,
            product_id=product_id,
            project_id=project_id,
            revision=product.revision,
            actor_id=member.id,
            operation_id=operation.id,
            changed_paths=["/bindings"],
            snapshot={**profile(product, project), **await scoped_snapshots(db, product)},
        )
    )
    await db.commit()
    headers(response, product.revision)
    return binding_view(binding, True)
