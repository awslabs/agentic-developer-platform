"""Security source modes and capability-specific repository filters."""

from copy import deepcopy

from sqlalchemy import select

from src.products.models import ProductSourceBinding


def assessment_exclusions(settings, capability):
    """Repository filters do not apply to a separately selected threat document.

    Document capture requires the entire immutable document and rejects filters.
    Keep configured repository exclusions intact for both code capabilities.
    """
    return [] if capability == "threat_model" else deepcopy(settings.get("exclusions", []))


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
