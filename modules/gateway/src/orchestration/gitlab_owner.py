"""Control-plane native owner access for accepted GitLab flow review and merge.

Gateway and the scheduled engine use the accepting human’s native permissions.
Project bots remain Developers;
no owner token reaches a worker or survives this context. Read transactions end
before provider I/O so subsequent authority checks cannot lock themselves out.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from src.agentauth.gitlab_execution import resolve_project
from src.agentauth.root_bindings import root_bindings
from src.gitlab.managed_source import native_oauth, resolve, validate_repository
from src.shared.database import get_session_factory
from src.shared.identity.resolver import resolve_root_user_entity_id
from src.shared.schemas.auth import TokenContext

from .accepted_node import contract_from_plan
from .execution_policy import Action
from .genesis import resolve_engine_genesis
from .gitlab_provider import GitlabFlowClient
from .models import OrchestrationFlow, OrchestrationNode, OrchestrationPullRequestBinding
from .policy_admission import load_in_force_policy
from .repository import OrchestrationRepository
from .repository_connection import connection_matches
from .review_cycle import CycleBlockedError


def refuse():
    raise CycleBlockedError("gitlab_flow_owner_authority_unavailable")


async def owner_authority(binding, *, merge=False):
    """Resolve the human from persisted acceptance, never a worker-supplied ID."""
    try:
        async with get_session_factory()() as db:
            current = await db.get(OrchestrationPullRequestBinding, binding.id)
            fields = (
                "org_id",
                "flow_id",
                "node_id",
                "attempt",
                "revision",
                "head_sha",
                "repo",
                "provider",
                "provider_instance",
                "provider_repository_id",
                "provider_pr_node_id",
                "pr_number",
                "installation_id",
                "state",
            )
            if current is None or current.superseded_at or any(getattr(current, k) != getattr(binding, k) for k in fields):
                refuse()
            flow = await db.get(OrchestrationFlow, binding.flow_id)
            node = await db.get(OrchestrationNode, binding.node_id)
            if (
                flow is None
                or node is None
                or flow.org_id != binding.org_id
                or node.org_id != binding.org_id
                or node.flow_id != flow.id
                or node.attempts != binding.attempt
                or flow.archived_at
                or not flow.product_id
                or not flow.project_id
                or binding.provider != "gitlab"
                or binding.installation_id is not None
                or (merge and flow.execution_paused)
            ):
                refuse()
            plan = await OrchestrationRepository(db).get_accepted_plan(org_id=flow.org_id, flow_id=flow.id)
            contract = contract_from_plan(flow, node, plan)
            inputs = await load_in_force_policy(db, org_id=flow.org_id, flow_id=flow.id)
            policy = inputs.policy
            if (
                inputs.refusal
                or policy is None
                or contract is None
                or inputs.plan_version != contract.plan_version
                or contract.product_id != flow.product_id
                or contract.project_id != flow.project_id
                or contract.node.repository_identity != binding.repo
                or not connection_matches(contract.node.repository_connection, binding)
                or contract.node.repository_identity not in policy.repository_ids
                or policy.org_id != flow.org_id
                or not policy.principal_id
                or not policy.policy_hash
                or not policy.policy_id
                or datetime.now(UTC) >= policy.expires_at
                or not policy.permits(Action.MERGE if merge else Action.REVIEW)
            ):
                refuse()
            genesis = await resolve_engine_genesis(db, org_id=flow.org_id, decision_id=plan.accepted_by_decision_id)
            if genesis.flow_id != flow.id:
                refuse()
            human = await resolve_root_user_entity_id(db, flow.org_id, genesis.root_human_id)
            principal = await resolve_root_user_entity_id(db, flow.org_id, policy.principal_id)
            if human != principal:
                refuse()
            # The persisted acceptance identifies the human; resolve() below
            # rechecks their current workspace, Product team and native home.
            # Native home access has no platform-admin exception, so do not
            # require an unrelated Cognito administrator lookup in the engine.
            actor = TokenContext(
                user_id=human,
                org_id=flow.org_id,
                team_id="",
                department_id="",
                account_type="human",
                expires_at=datetime.now(UTC) + timedelta(seconds=30),
            )
            matches = [
                row
                for row in root_bindings()
                if row.source == "gitlab"
                and row.tenant_id == flow.org_id
                and row.product_id == flow.product_id
                and row.adp_project_id == flow.project_id
                and row.instance == binding.provider_instance
                and row.project_id == binding.provider_repository_id
                and row.repo == binding.repo
            ]
            if len(matches) != 1:
                refuse()
            registration = matches[0]
            await resolve_project(db, registration, lock=False)
            connection = await resolve(db, actor, flow.product_id, project_id=flow.project_id)
            if connection is None or connection.instance_url != binding.provider_instance:
                refuse()
            return connection, (plan.version, policy.policy_hash, registration)
    except CycleBlockedError:
        raise
    except Exception:
        refuse()


class OwnerClient(GitlabFlowClient):
    def __init__(self, binding, *, client, headers, authorize, merge):
        super().__init__(binding, {}, client=client, headers=headers)
        self.authorize, self.merge = authorize, merge

    async def request(self, method, path, **kwargs):
        # Even control-plane callers cannot reuse the native owner for arbitrary writes.
        if method != "GET" and not (
            self.merge
            and method == "PUT"
            and path == f"/merge_requests/{self.binding.pr_number}/merge"
            and (kwargs.get("body") or {}).get("sha") == self.binding.head_sha
        ):
            refuse()
        await self.authorize(mutation=method != "GET")
        return await super().request(method, path, **kwargs)


@asynccontextmanager
async def owner_client(binding, *, client=None, reauthorize=None):
    merge = reauthorize is not None
    connection, fence = await owner_authority(binding, merge=merge)

    async def authorize(*, mutation=False):
        current, revision = await owner_authority(binding, merge=merge)
        if current != connection or revision != fence:
            refuse()
        if mutation:
            # Full engine review, claim, budget and current action admission.
            await reauthorize()

    async with native_oauth(connection) as (native_client, headers):
        api = OwnerClient(binding, client=client or native_client, headers=headers, authorize=authorize, merge=merge)
        project = await api.get("/")
        validate_repository(connection, project)
        if project.get("id") != binding.provider_repository_id or project.get("path_with_namespace") != binding.repo:
            refuse()
        yield api
