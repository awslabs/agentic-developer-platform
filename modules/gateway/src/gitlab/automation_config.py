"""Shared defaults for automatic Product repository provisioning."""

from sqlalchemy import select

from src.products.models import ProductProjectBinding, Project

DEFAULT_PERSONAS = frozenset(
    {"aidlc", *(f"agent-codex-{name}" for name in ("developer", "architect", "product", "intent-refinement", "reviewer", "pm"))}
)


async def active_base_project(db, product):
    return await db.scalar(
        select(ProductProjectBinding.project_id)
        .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
        .where(
            ProductProjectBinding.tenant_id == product.tenant_id,
            ProductProjectBinding.product_id == product.id,
            ProductProjectBinding.valid_to.is_(None),
            ProductProjectBinding.is_base.is_(True),
            Project.archived_at.is_(None),
        )
    )
