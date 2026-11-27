"""Capture Product attribution from an authenticated GitHub execution, not headers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src.products.models import ProductSourceBinding, ProjectRun
from src.products.work_scope import ProjectScopeError, authorize_project_selection, bind_run, resolve_run_project


def _text(execution, key, kind="S"):
    if key not in execution:
        return None
    value = execution[key]
    if not isinstance(value, dict) or set(value) != {kind} or not isinstance(value[kind], str) or not value[kind]:
        raise ProjectScopeError("GitHub execution metadata is invalid.")
    return value[kind]


async def resolve_github_run_project(db, *, binding, execution):
    """Resolve a normal GitHub mention's repository to one current Project.

    Only the model authentication boundary calls this, after authenticating the
    run and reading its protected execution. A repository with no Product
    binding retains ordinary workspace/user budgets. A known but unusable
    binding must never turn into that compatibility path.
    """
    from src.products.routes import require_profile_admission
    from src.products.source_routes import connection_access
    from src.shared.schemas.auth import TokenContext

    if (
        not isinstance(execution, dict)
        or execution.get("tenant_id") != {"S": binding.tenant_id}
        or execution.get("invocation_id") != {"S": binding.run_id}
        or binding.is_human_rooted is not True
    ):
        raise ProjectScopeError("GitHub execution attribution is unavailable.")
    parent = _text(execution, "parent_principal")
    if parent is not None:
        parent_id, separator, attempt = parent.rpartition("#")
        if not separator or not parent_id or not attempt.isascii() or not attempt.isdecimal() or int(attempt) < 1 or parent_id == binding.run_id:
            raise ProjectScopeError("GitHub parent execution is invalid.")
        binding = replace(binding, session_id=parent_id)
    existing = await resolve_run_project(db, binding=binding)
    captured = await db.get(ProjectRun, (binding.tenant_id, binding.run_id), populate_existing=True)
    # Explicit engine attribution is authoritative; this helper adds only the
    # missing repository default, never another interpretation of a flow.
    if existing is not None and binding.flow_id:
        return existing
    repository_id = _text(execution, "provider_repository_id", "N")
    query = select(ProductSourceBinding).where(
        ProductSourceBinding.tenant_id == binding.tenant_id,
        ProductSourceBinding.kind == "repository",
        ProductSourceBinding.provider == "github",
    )
    if repository_id is None:
        if existing is not None:
            return existing
        # Old executions without immutable repository identity cannot select a
        # Project by a mutable path. Preserve them only in an unbound workspace.
        if await db.scalar(query.limit(1)) is not None:
            raise ProjectScopeError("GitHub repository identity is unavailable.")
        return None
    if not repository_id.isascii() or not repository_id.isdecimal() or not 0 < len(repository_id) <= 20 or int(repository_id) < 1:
        raise ProjectScopeError("GitHub repository identity is invalid.")
    query = query.where(ProductSourceBinding.native_id == str(int(repository_id)))
    candidates = (await db.scalars(query.execution_options(populate_existing=True))).all()
    if not candidates:
        if existing is not None and captured.parent_run_id:
            return existing
        if existing is not None:
            raise ProjectScopeError("The run's repository binding is unavailable.")
        return None
    require_profile_admission()
    active = [row for row in candidates if row.unlinked_at is None]
    if len(active) != 1:
        raise ProjectScopeError("Select one active Project binding for this GitHub repository.")
    source = active[0]
    # The 15-minute observation deadline governs content freshness. It cannot
    # expire execution authority; current connection revocation is checked below.
    if source.installation_id is None or source.status != "healthy":
        raise ProjectScopeError("The GitHub repository binding requires verification.")
    selected = await authorize_project_selection(db, user_id=binding.root_human_id, tenant_id=binding.tenant_id, project_id=source.project_id)
    if existing is not None and (existing.product_id, existing.project_id) != (selected.product_id, selected.project_id):
        raise ProjectScopeError("This run already belongs to another Project.")
    # Reconstruct only the authenticated human's ordinary connection access.
    # This is not a new login or an administrator impersonation.
    actor = TokenContext(
        user_id=binding.root_human_id,
        org_id=binding.tenant_id,
        team_id="",
        department_id="",
        account_type="human",
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    connection = await connection_access(db, actor, source, refresh=True)
    installation_id = _text(execution, "installation_id", "N")
    observed = source.observed or {}
    repo = _text(execution, "repo")
    if (
        connection is None
        or connection.installation_id != installation_id
        or not isinstance(observed, dict)
        or observed.get("native_id") != source.native_id
        or observed.get("namespace") != source.namespace
        or not isinstance(repo, str)
        or "/" not in repo
        or connection.provider_scope_id not in (source.namespace, repo.split("/", 1)[0], f"personal:{source.namespace}:{binding.root_human_id}")
    ):
        raise ProjectScopeError("The GitHub repository connection no longer matches this run.")
    return await bind_run(
        db,
        scope=selected,
        run_id=binding.run_id,
        owner_user_id=binding.root_human_id,
        flow_id=existing.flow_id if existing else None,
        parent_run_id=captured.parent_run_id if captured else (binding.session_id or binding.correlation_id),
    )
