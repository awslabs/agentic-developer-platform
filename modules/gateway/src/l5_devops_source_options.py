"""Project current repository bindings into DevOps setup without changing pins."""

import re

from sqlalchemy import select

from src.products.models import ProductSourceBinding
from src.products.source_routes import binding_view


async def repository_options(db, *, tenant_id, product_id, project_id, allowed):
    """Use the shared Product catalog and the caller's current source authority.

    New Product repositories need not be mirrored in legacy basic.repositories.
    Only a healthy, immutable observation can supply a selectable commit; this
    read never discovers a branch, advances a pin or changes configuration.
    """
    rows = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == tenant_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.kind == "repository",
                ProductSourceBinding.provider.in_(("github", "gitlab")),
                ProductSourceBinding.status == "healthy",
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .order_by(ProductSourceBinding.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    sources = []
    for binding in rows:
        connection_id = binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id
        observed = binding.observed or {}
        revision = observed.get("source_revision")
        if (
            (connection_id, binding.native_id) not in allowed
            or binding.managed_gitlab_product_id not in (None, product_id)
            or binding_view(binding, True)["status"] != "healthy"
            or observed.get("namespace") != binding.namespace
            or observed.get("native_id") != binding.native_id
            or not isinstance(revision, str)
            or re.fullmatch(r"[a-f0-9]{40}", revision) is None
            or (binding.desired or {}).get("source_revision") not in (None, revision)
        ):
            continue
        reference = {
            "tenant_id": tenant_id,
            "project_id": project_id,
            "source_connection_id": connection_id,
            "record_type": "repository_commit",
            "record_id": binding.native_id,
            "record_revision": revision,
        }
        if reference not in sources:
            sources.append(reference)
    return sources
