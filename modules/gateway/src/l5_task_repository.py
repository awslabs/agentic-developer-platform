"""Current Product repository authority shared by L5 Task producers."""

import asyncio
import re

from fastapi import HTTPException


async def source_repository(db, actor, run, source, *, target=None, github_client=None, lock=True):
    """Resolve the Product connection UUID through current installation ownership.

    A Product may already select the candidate commit by verification time. Its
    current repository/connection must remain authorized; original commit lineage
    is proven separately from the Task's immutable staging/publication receipts.
    """
    from sqlalchemy import or_, select

    from src.admin.connections.github_client import GitHubAppClient, github_account_id
    from src.products.l5_branch_sources import repository_owned_by_mapping
    from src.products.models import ProductSourceBinding
    from src.products.routes import scoped_product
    from src.products.source_routes import connection_access

    denied = HTTPException(404, detail={"code": "not_found"})
    if source.get("tenant_id") != actor.org_id or source.get("project_id") != run.project_id or source.get("record_type") != "repository_commit":
        raise denied
    await scoped_product(db, actor, run.product_id, run.project_id)
    query = (
        select(ProductSourceBinding)
        .where(
            ProductSourceBinding.tenant_id == actor.org_id,
            ProductSourceBinding.project_id == run.project_id,
            or_(
                (ProductSourceBinding.provider == "github") & (ProductSourceBinding.installation_id == source["source_connection_id"]),
                (ProductSourceBinding.provider == "gitlab")
                & (ProductSourceBinding.managed_gitlab_product_id == run.product_id)
                & (ProductSourceBinding.managed_gitlab_product_id == source["source_connection_id"]),
            ),
            ProductSourceBinding.native_id == source["record_id"],
            ProductSourceBinding.kind == "repository",
            ProductSourceBinding.unlinked_at.is_(None),
            ProductSourceBinding.status != "revoked",
        )
        .execution_options(populate_existing=True)
    )
    # Only the explicitly read-only Product GET stores omit effect fences.
    # Fresh reads still validate current source and connection ownership.
    if lock:
        query = query.with_for_update()
    matches = (await db.scalars(query)).all()
    if len(matches) != 1:
        raise denied
    binding = matches[0]
    if binding.provider == "gitlab":
        from src.l5_gitlab_remediation_source import repository as gitlab_repository

        if target is not None:
            raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
        return await gitlab_repository(db, actor, run, binding, lock=lock)
    if target is not None and (binding.id != target["source_binding_id"] or binding.generation != target["source_binding_generation"]):
        raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
    mapping = await connection_access(db, actor, binding, lock=lock, refresh=True)
    if mapping is None or not github_account_id(mapping.installation_id) or not github_account_id(binding.native_id):
        raise denied
    owned_client = github_client is None
    if owned_client:
        from src.admin.connections.service import _get_github_app_credentials

        try:
            app_id, private_key = _get_github_app_credentials()
        except Exception:
            raise HTTPException(503, detail={"code": "remediation_repository_unavailable"}) from None
        if not app_id or not private_key:
            raise HTTPException(503, detail={"code": "remediation_repository_unavailable"})
        github_client = GitHubAppClient(app_id, private_key)
    try:
        async with asyncio.timeout(25):
            repository = await github_client.get_installation_repository(int(mapping.installation_id), int(binding.native_id))
        name = repository.get("full_name")
        if (
            not repository_owned_by_mapping(repository, binding, mapping)
            or not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
        ):
            raise denied
        return {
            "provider": "github",
            "repository_id": binding.native_id,
            "repository": name,
            "connection_id": f"installation:{mapping.installation_id}",
            **({"base_branch": target["selector"]["record_revision"]} if target is not None else {}),
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, detail={"code": "remediation_repository_unavailable"}) from None
    finally:
        if owned_client:
            await github_client.aclose()
