"""Read Product/Project context from an authenticated forge producer.

Discovery does not create attribution, select a base Project, or grant execution
authority. Callers verify the source and current owner before this read; GitLab
also supplies its admitted Product root. Issue text never selects the scope.
"""

import json
import re

from fastapi import HTTPException
from sqlalchemy import select

from src.admin.installations.resolver import InstallationOwnershipError, assert_installation_owned_by
from src.orchestration.repository_connection import validate_provider_scope
from src.products.models import Product, ProductProjectBinding, ProductSourceBinding, Project
from src.products.work_scope import ProjectScopeError, authorize_project_selection
from src.shared.identity.product_authority import stored_product_actor
from src.shared.identity.product_scope import product_member, product_visibility_scope
from src.shared.models.vault import ChannelTenantMap

MAX_CHOICES = 8
MAX_CONTEXT_BYTES = 6000


def _selection(product, project):
    return {"product": {"id": product.id, "name": product.name}, "project": {"id": project.id, "name": project.name}}


async def _current_pair(db, *, tenant, human, product_id, project_id, revision=None):
    # Supplying BOTH IDs avoids resolve_project's legacy base-Project repair.
    scope = await authorize_project_selection(db, user_id=human, tenant_id=tenant, product_id=product_id, project_id=project_id)
    if scope is None or (revision is not None and scope.relationship_revision != revision):
        raise ProjectScopeError("Run Project attribution is no longer current.")
    product = await db.get(Product, (tenant, product_id), populate_existing=True)
    project = await db.get(Project, (tenant, project_id), populate_existing=True)
    return _selection(product, project)


def _bounded(result):
    while len(json.dumps(result).encode()) > MAX_CONTEXT_BYTES:
        if result["status"] != "selection_required" or len(result["choices"]) <= 1:
            raise ProjectScopeError("Repository context exceeds the response limit.")
        result["choices"].pop()
        result["choices_truncated"] = True
    return result


async def _github_pairs(db, *, source, tenant, human, installation):
    try:
        await assert_installation_owned_by(tenant, installation, db=db)
    except InstallationOwnershipError:
        raise ProjectScopeError("Repository connection ownership is unavailable.") from None
    member = await product_member(db, user_id=human, org_id=tenant)
    try:
        actor = await stored_product_actor(db, user_id=human, tenant_id=tenant)
    except HTTPException:
        return [], False
    # Filter current visibility IN SQL before the limit, so hidden associations
    # neither leak nor make an accessible unique mapping look ambiguous.
    query = (
        select(Product, Project)
        .select_from(ProductProjectBinding)
        .join(Product, (Product.tenant_id == ProductProjectBinding.tenant_id) & (Product.id == ProductProjectBinding.product_id))
        .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
        .join(
            ProductSourceBinding,
            (ProductSourceBinding.tenant_id == ProductProjectBinding.tenant_id)
            & (ProductSourceBinding.project_id == ProductProjectBinding.project_id),
        )
        .join(ChannelTenantMap, ChannelTenantMap.id == ProductSourceBinding.installation_id)
        .where(
            ProductProjectBinding.tenant_id == tenant,
            ProductProjectBinding.valid_to.is_(None),
            Product.archived_at.is_(None),
            Project.archived_at.is_(None),
            product_visibility_scope(member, tenant, is_platform_admin=actor.is_admin),
            ProductSourceBinding.kind == "repository",
            ProductSourceBinding.provider == "github",
            ProductSourceBinding.native_id == str(source["repository_id"]),
            ProductSourceBinding.unlinked_at.is_(None),
            ProductSourceBinding.status.in_(("healthy", "degraded")),
            ChannelTenantMap.provider == "github",
            ChannelTenantMap.org_id == tenant,
            ChannelTenantMap.installation_id == str(installation),
            ChannelTenantMap.ownership_disputed.is_(False),
        )
        .distinct()
        .order_by(Product.id, Project.id)
        .limit(MAX_CHOICES + 1)
        .execution_options(populate_existing=True)
    )
    rows = (await db.execute(query)).all()
    return [_selection(product, project) for product, project in rows[:MAX_CHOICES]], len(rows) > MAX_CHOICES


async def resolve_source_work_context(db, *, tenant_id, human_id, source, installation_id=None, admitted_project=None):
    """Read context for a verified producer's source, without fabricating a run.

    GitHub inputs come from the authenticated webhook Lambda. GitLab supplies
    its already-authorized Product root; that explicit scope takes precedence.
    This function creates neither a ProjectRun nor a default Project.
    """
    try:
        provider, instance = validate_provider_scope(source["provider"], source["instance"])
        if (
            set(source) != {"provider", "instance", "repository_id", "repository", "issue"}
            or not isinstance(tenant_id, str)
            or not tenant_id
            or not isinstance(human_id, str)
            or not human_id
            or type(source["repository_id"]) is not int
            or source["repository_id"] < 1
            or type(source["issue"]) is not int
            or source["issue"] < 1
            or not isinstance(source["repository"], str)
            or len(source["repository"]) > 512
            or re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", source["repository"]) is None
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise ProjectScopeError("Verified repository context is unavailable.") from None
    result = {"schema_version": 1, "status": "unbound", "source": dict(source), "choices": []}
    with db.no_autoflush:
        if provider == "gitlab":
            if (
                not isinstance(admitted_project, dict)
                or set(admitted_project) != {"product_id", "project_id", "relationship_revision"}
                or not isinstance(admitted_project["product_id"], str)
                or not admitted_project["product_id"]
                or not isinstance(admitted_project["project_id"], str)
                or not admitted_project["project_id"]
                or type(admitted_project["relationship_revision"]) is not int
                or admitted_project["relationship_revision"] < 1
            ):
                raise ProjectScopeError("GitLab requires its admitted Product root.")
            selected = await _current_pair(
                db,
                tenant=tenant_id,
                human=human_id,
                product_id=admitted_project["product_id"],
                project_id=admitted_project["project_id"],
                revision=admitted_project["relationship_revision"],
            )
        else:
            if admitted_project is not None or type(installation_id) is not int or installation_id < 1:
                raise ProjectScopeError("GitHub requires its verified installation.")
            choices, truncated = await _github_pairs(
                db,
                source=source,
                tenant=tenant_id,
                human=human_id,
                installation=installation_id,
            )
            if len(choices) != 1:
                return _bounded(
                    {
                        **result,
                        "status": "selection_required" if choices else "unbound",
                        "choices": choices,
                        **({"choices_truncated": True} if truncated else {}),
                    }
                )
            selected = choices[0]
    return _bounded({**result, "status": "resolved", **selected})
