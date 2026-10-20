"""Retire only a verified evaluation Product while retaining its immutable history."""

from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, Project
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.organization import Organization


class FixtureOwnershipError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise FixtureOwnershipError(reason)


async def retire_run_product(db: AsyncSession, manifest: dict) -> dict:
    """Atomically hide one run-owned default scope; never purge history or shared assets."""
    require(isinstance(manifest, dict), "Protected Product fixture manifest missing")
    tenant_id, actor_id, run_id = (manifest.get(key) for key in ("tenant_id", "actor_id", "run_id"))
    source_revision, key = manifest.get("source_revision"), manifest.get("idempotency_key")
    require(
        isinstance(run_id, str)
        and re.fullmatch(r"[a-z0-9-]{8,64}", run_id)
        and isinstance(source_revision, str)
        and re.fullmatch(r"[a-f0-9]{40}", source_revision)
        and isinstance(key, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key)
        and isinstance(tenant_id, str)
        and tenant_id
        and isinstance(actor_id, str)
        and actor_id,
        "Product fixture requires a pinned run, actor and original create key",
    )
    tenant = await db.scalar(select(Organization).where(Organization.id == tenant_id))
    require(tenant is not None and tenant.name.startswith("eval-regression-"), "Product fixture tenant is not an evaluation workspace")
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    create = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == tenant_id,
            ProductOperation.actor_id == actor_id,
            ProductOperation.operation == "createProduct",
            ProductOperation.key_hash == key_hash,
        )
    )
    require(create is not None and create.product_id and create.project_id, "Original scoped Product create receipt is missing")
    body = create.request
    require(
        isinstance(body, dict)
        and body.get("name") in (f"eval-product-{run_id}", f"Owned Product {run_id}")
        and body.get("starting_point") == "idea"
        and body.get("project") == {"mode": "create"}
        and create.request_hash == hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "Product fixture create request does not match the run",
    )
    require(
        manifest.get("product_id") in (None, create.product_id) and manifest.get("project_id") in (None, create.project_id),
        "Product fixture receipt differs from the original create",
    )
    product = await db.scalar(
        select(Product)
        .where(
            Product.tenant_id == tenant_id,
            Product.id == create.product_id,
        )
        .with_for_update()
    )
    project = await db.scalar(
        select(Project)
        .where(
            Project.tenant_id == tenant_id,
            Project.id == create.project_id,
        )
        .with_for_update()
    )
    require(
        product is not None
        and project is not None
        and product.owner_user_id == actor_id
        and product.created_by == actor_id
        and project.owner_user_id == actor_id
        and project.name == body["name"],
        "Product fixture owner or default Project differs",
    )
    bindings = (
        await db.scalars(
            select(ProductProjectBinding)
            .where(
                ProductProjectBinding.tenant_id == tenant_id,
                or_(ProductProjectBinding.project_id == project.id, ProductProjectBinding.product_id == product.id),
            )
            .with_for_update()
        )
    ).all()
    require(len(bindings) == 1 and bindings[0].product_id == product.id, "Product fixture Project is shared or rebound")
    require(
        bindings[0].provenance == {"actor_id": actor_id, "source": "direct_input"},
        "Product fixture binding provenance differs from the original create",
    )
    operations = (
        await db.scalars(
            select(ProductOperation).where(
                ProductOperation.tenant_id == tenant_id,
                ProductOperation.product_id == product.id,
            )
        )
    ).all()
    require(
        all(
            op.actor_id == actor_id and op.project_id == project.id and op.operation in ("createProduct", "updateProduct", "changeLifecycle")
            for op in operations
        ),
        "Product fixture has an unknown or external operation",
    )
    changes = (
        await db.scalars(
            select(ProductChange).where(
                ProductChange.tenant_id == tenant_id,
                ProductChange.product_id == product.id,
            )
        )
    ).all()
    allowed_paths = {
        "/product",
        "/project",
        "/product/name",
        "/product/purpose",
        "/product/intended_users",
        "/product/archived_at",
        "/fixture_cleanup",
    }
    require(
        all(
            change.actor_id == actor_id
            and (
                change.project_id == project.id
                or (
                    change.project_id is None
                    and isinstance(change.snapshot, dict)
                    and isinstance(scopes := change.snapshot.get("scope_snapshots"), dict)
                    and set(scopes) == {project.id}
                    and isinstance(scopes[project.id], dict)
                    and scopes[project.id].get("tenant_id") == tenant_id
                    and scopes[project.id].get("product_id") == product.id
                    and scopes[project.id].get("project_id") == project.id
                )
            )
            and change.operation_id in {op.id for op in operations}
            and set(change.changed_paths) <= allowed_paths
            for change in changes
        ),
        "Product fixture has external or configured history",
    )

    require(
        product.team_id is None
        and product.domain is None
        and not product.goals
        and not project.configuration
        and not project.provenance
        and project.execution_policy_ref is None
        and project.budget_policy_ref is None,
        "Product fixture has configured or provider resources",
    )
    receipt = create.receipt or {}
    if receipt.get("fixture_removed") is True:
        require(
            receipt.get("run_id") == run_id
            and product.archived_at is not None
            and project.archived_at is not None
            and bindings[0].valid_to is not None,
            "Product fixture tombstone does not match the recorded removal",
        )
        return dict(receipt)
    require(
        product.archived_at is None
        or any(
            operation.operation == "changeLifecycle"
            and isinstance(operation.request, dict)
            and operation.request.get("action") == "archive"
            and isinstance(operation.receipt, dict)
            and operation.receipt.get("revision") == product.revision
            and change.operation_id == operation.id
            and change.revision == product.revision
            and change.changed_paths == ["/product/archived_at"]
            and isinstance(change.snapshot, dict)
            and change.snapshot.get("archived_at") == product.archived_at.isoformat()
            for operation in operations
            for change in changes
        ),
        "Product fixture archive has no matching owned lifecycle receipt",
    )
    require(
        bindings[0].valid_to is None and project.archived_at is None and product.name in (body["name"], body["name"] + "-edited"),
        "Product fixture is already removed or has an unexpected identity",
    )
    now = utcnow()
    bindings[0].valid_to = now
    product.archived_at = project.archived_at = now
    product.lifecycle_status = "retired"
    project.state = "archived"
    product.revision += 1
    receipt = {**receipt, "fixture_removed": True, "run_id": run_id, "cleanup_revision": product.revision}
    create.receipt = receipt
    db.add(
        ProductChange(
            tenant_id=tenant_id,
            id=new_uuid(),
            product_id=product.id,
            project_id=project.id,
            operation_id=create.id,
            actor_id=actor_id,
            revision=product.revision,
            changed_paths=["/fixture_cleanup"],
            snapshot={},
            source_revisions=[source_revision],
            relationship_versions=[{"binding_id": bindings[0].id, "valid_to": now.isoformat()}],
        )
    )
    await db.flush()
    return receipt
