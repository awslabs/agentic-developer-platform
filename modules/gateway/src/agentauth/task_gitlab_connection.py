"""Task access through an existing Product-owned GitLab automation registration.

Standing Task policies select a registered connection, never a URL or credential.
The project bot stays in Gateway; every provider request rechecks live authority.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import ProviderUnavailableError
from src.agentauth.gitlab_execution import project_credential, resolve_project
from src.agentauth.root_bindings import root_bindings
from src.gitlab.automation_registry import identity
from src.orchestration.gitlab_provider import GitlabFlowClient
from src.orchestration.review_cycle import CycleBlockedError


def connection_id(registration):
    return "gitlab:" + identity(registration.instance, registration.project_id)


async def resolve_connection(db, tenant, binding):
    candidates = [
        row
        for row in await run_in_threadpool(root_bindings)
        if row.source == "gitlab"
        and row.tenant_id == tenant
        and connection_id(row) == binding["connection_id"]
        and str(row.project_id) == binding["repository_id"]
        and row.repo == binding["repository"]
        and row.instance == binding.get("provider_instance")
        and "agent-codex-developer" in row.personas
    ]
    if len(candidates) != 1:
        raise OperationRefusedError("Task GitLab connection is not registered for this tenant")
    registration = candidates[0]
    try:
        await resolve_project(db, registration, lock=False)
    except BootstrapRefusedError:
        raise OperationRefusedError("Task GitLab Product automation is unavailable") from None
    return registration


class TaskGitlabClient(GitlabFlowClient):
    def __init__(self, registration, credential, authorize, client, *, headers=None):
        super().__init__(
            SimpleNamespace(
                provider_instance=registration.instance,
                provider_repository_id=registration.project_id,
                repo=registration.repo,
            ),
            credential,
            client=client,
            headers=headers,
        )
        self.authorize = authorize

    async def request(self, method, path, **kwargs):
        await self.authorize()
        try:
            return await super().request(method, path, **kwargs)
        except CycleBlockedError as error:
            raise OperationRefusedError(str(error)) from None


@asynccontextmanager
async def task_client(*, db, tenant, binding, reauthorize, provider_client=None):
    async def authorize():
        await reauthorize()
        current = await resolve_connection(db, tenant, binding)
        if current != registration:
            raise OperationRefusedError("Task GitLab registration changed")

    await reauthorize()
    registration = await resolve_connection(db, tenant, binding)
    try:
        credential = await run_in_threadpool(project_credential, {**registration.model_dump(mode="json"), "issue": 0})
    except BootstrapRefusedError:
        raise OperationRefusedError("Task GitLab project credential is unavailable") from None
    await authorize()
    owned = provider_client is None
    client = provider_client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        yield TaskGitlabClient(registration, credential, authorize, client)
    except httpx.HTTPError:
        raise ProviderUnavailableError("Task GitLab provider unavailable") from None
    finally:
        if owned:
            await client.aclose()


@asynccontextmanager
async def merge_client(*, db, tenant, binding, actor, reauthorize, provider_client=None):
    """Use the consenting owner's native permissions; never elevate the bot.

    Publication CI readers use ordinary Product read rights. Merge callers also
    validate retained Task and Product auto-merge intent before any write. Tokens
    are short-lived and revoked on exit.
    """
    from src.gitlab.managed_source import native_oauth, resolve, validate_repository

    if actor is None or actor.account_type != "human" or actor.org_id != tenant:
        raise OperationRefusedError("GitLab Task merge requires its current human owner")
    registration = await resolve_connection(db, tenant, binding)

    async def authorize():
        await reauthorize()
        if await resolve_connection(db, tenant, binding) != registration:
            raise OperationRefusedError("Task GitLab registration changed")
        current = await resolve(db, actor, registration.product_id, project_id=registration.adp_project_id)
        if current != connection:
            raise OperationRefusedError("GitLab Task merge owner access changed")

    await reauthorize()
    connection = await resolve(db, actor, registration.product_id, project_id=registration.adp_project_id)
    if connection is None or connection.instance_url != registration.instance:
        raise OperationRefusedError("GitLab Task merge owner is unavailable")
    async with native_oauth(connection) as (native_client, headers):
        api = TaskGitlabClient(registration, {}, authorize, provider_client or native_client, headers=headers)
        project = await api.get("/")
        validate_repository(connection, project)
        if project.get("id") != registration.project_id or project.get("path_with_namespace") != registration.repo:
            raise OperationRefusedError("GitLab Task merge repository changed")
        yield api
