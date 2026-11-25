"""Expose the existing registered-commit path for managed GitLab sources."""

from copy import deepcopy

from sqlalchemy import select

from src.products.models import ProductSourceBinding


async def registered_revision_sources(db, tenant_id, project_id, sources):
    rows = (
        await db.scalars(
            select(ProductSourceBinding).where(
                ProductSourceBinding.tenant_id == tenant_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.kind == "repository",
                ProductSourceBinding.provider == "gitlab",
                ProductSourceBinding.managed_gitlab_product_id.is_not(None),
                ProductSourceBinding.unlinked_at.is_(None),
                ProductSourceBinding.status != "revoked",
            )
        )
    ).all()
    identities = {(row.managed_gitlab_product_id, row.native_id) for row in rows}
    return [
        deepcopy(source)
        for source in sources
        if source["record_type"] == "repository_commit" and (source["source_connection_id"], source["record_id"]) in identities
    ]
