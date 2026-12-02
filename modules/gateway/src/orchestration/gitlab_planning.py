"""Resolve planning input from a registered GitLab Product project."""

from types import SimpleNamespace

from starlette.concurrency import run_in_threadpool

from src.agentauth.gitlab_execution import project_credential

from .gitlab_provider import GitlabFlowClient
from .gitlab_repository import resolve_registration
from .planning import PlanningError, ResolvedRepository
from .repository_binding import RepositoryBindingError, resolve_story_repository
from .tracker_provider import GitlabTrackerProvider


async def repository(session, *, tenant_id, name, issue, connection, product_id, project_id):
    if not product_id or not project_id or not name:
        raise PlanningError("gitlab_product_binding_required", "Select the Product, Project and GitLab repository before planning.")
    try:
        verified = await resolve_story_repository(
            session,
            tenant_id=tenant_id,
            name=name,
            repository_id=connection.project_id,
            issue=int(issue) if issue else None,
            operation="preview" if issue else "evaluate",
            installation_id=None,
            connection=connection,
            product_id=product_id,
            project_id=project_id,
        )
    except RepositoryBindingError as error:
        raise PlanningError(error.code, "The GitLab repository could not be verified for this Product and Project.") from None
    return ResolvedRepository(verified.full_name, None, True, verified.repository_id, "gitlab", verified.provider_instance)


async def tracker(session, *, tenant_id, connection, product_id, project_id):
    registration = await resolve_registration(
        session,
        tenant_id=tenant_id,
        connection=connection,
        product_id=product_id,
        project_id=project_id,
    )
    credential = await run_in_threadpool(project_credential, {**registration.model_dump(mode="json"), "issue": 0})
    binding = SimpleNamespace(
        org_id=tenant_id, repo=registration.repo, provider_repository_id=registration.project_id, provider_instance=registration.instance
    )
    return GitlabTrackerProvider(client=GitlabFlowClient(binding, credential))
