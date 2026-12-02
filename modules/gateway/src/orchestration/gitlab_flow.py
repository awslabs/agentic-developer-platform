"""GitLab Product attribution for the existing approved flow dispatch path."""

from __future__ import annotations

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.chat_authority import tenant_member_principal
from src.agentauth.gitlab_execution import GITLAB_PERSONAS, resolve_product, resolve_project, validate_product_execution
from src.gitlab.homes import desired_members
from src.products.models import ProjectRun

from .gitlab_repository import resolve_registration


def execution_violations(proposal):
    import os

    from .proposal import Violation

    if not any(node.repository_connection is not None and node.repository_connection.provider == "gitlab" for node in proposal.nodes):
        return []
    if os.environ.get("ADP_GITLAB_FLOW_ENABLED", "false").lower() != "true":
        return [Violation("gitlab_flow_unavailable", "GitLab delivery execution is not enabled on this deployment", "flow")]
    return acceptance_violations(proposal)


def acceptance_violations(proposal):
    """Refuse execution adapters that are not installed before accepting a flow.

    Drafts may describe future capabilities. Acceptance must never leave a story
    queued for a GitHub deployment adapter or an unsupported default persona.
    """
    from .proposal import Violation

    gitlab = {
        node.address: node for node in proposal.nodes if node.repository_connection is not None and node.repository_connection.provider == "gitlab"
    }
    violations = []
    policy = proposal.execution_policy or proposal.proposed_execution_policy
    deployment = policy is not None and (policy.environment_connection_ids or "deploy" in set(policy.allowed_actions).union(policy.human_gates))
    for node in gitlab.values():
        if node.kind != "story":
            continue
        assignment = node.executor
        if assignment is None or assignment.role != "develop" or assignment.persona != "agent-codex-developer":
            violations.append(
                Violation("gitlab_executor_unavailable", "GitLab delivery stories require the agent-codex-developer develop executor", node.address)
            )
        if node.operational_release_binding is not None or (deployment and node.delivery_mode != "code_only"):
            violations.append(
                Violation(
                    "gitlab_deployment_unavailable",
                    "GitLab CI deployment is not available; accept code_only delivery with verified-merge evidence or retain this plan as a draft",
                    node.address,
                )
            )
    for node in proposal.nodes:
        parents = [gitlab[edge.from_address] for edge in proposal.edges if edge.to_address == node.address and edge.from_address in gitlab]
        if node.kind != "eval" or not node.evaluation or not (parents or node.address in gitlab):
            continue
        runner = node.evaluation.get("runner", {})
        connection = runner.get("repository_connection")
        if (
            node.evaluation.get("evidence_schema") != "repository-evaluation/v1"
            or not isinstance(connection, dict)
            or connection.get("provider") != "gitlab"
            or any(parent.repository_connection.model_dump(mode="json") != connection for parent in parents)
        ):
            violations.append(
                Violation(
                    "gitlab_evaluation_unavailable",
                    "GitLab machine evaluation requires repository-evaluation/v1 bound to the same registered project as its predecessors",
                    node.address,
                )
            )
    return violations


async def prepare_context(session, *, node, contract, user_id, authority_human_id, envelope):
    connection = contract.node.repository_connection
    registration = await resolve_registration(
        session, tenant_id=node.org_id, connection=connection, product_id=contract.product_id, project_id=contract.project_id
    )
    persona = envelope["persona"]
    if persona not in GITLAB_PERSONAS or persona not in registration.personas:
        raise BootstrapRefusedError("GitLab flow persona is not registered for this Product")
    product, relation, home = await resolve_project(session, registration)
    members = await desired_members(session, product)
    matches = []
    for login, member in members.items():
        if member["access_level"] < 30 or login not in home.members:
            continue
        human = await tenant_member_principal(session, node.org_id, member["subject"])
        if human.id == user_id:
            matches.append(str(home.members[login]))
    if len(matches) != 1:
        raise BootstrapRefusedError("The flow approver requires current GitLab Product membership")
    # Reuse the native membership check; the engine's stored approval remains
    # the authority source and is never converted into a fabricated webhook.
    await resolve_product(session, registration, matches[0])
    context = {
        **registration.model_dump(mode="json"),
        "subject": matches[0],
        "human_id": user_id,
        "authority_human_id": authority_human_id,
        "relationship_revision": relation.relationship_revision,
        "issue": envelope["source_ref"]["issue"],
        "persona": persona,
        "flow_id": node.flow_id,
        "node_id": node.id,
        "node_attempt": node.attempts,
    }
    attribution = dict(
        product_id=product.id,
        project_id=relation.project_id,
        flow_id=node.flow_id,
        owner_user_id=user_id,
        relationship_revision=relation.relationship_revision,
    )
    existing = await session.get(ProjectRun, (node.org_id, envelope["message_id"]))
    if existing is None:
        session.add(ProjectRun(tenant_id=node.org_id, run_id=envelope["message_id"], **attribution))
    elif any(getattr(existing, key) != value for key, value in attribution.items()):
        raise BootstrapRefusedError("GitLab flow Product attribution conflict")
    envelope.update(product_id=product.id, project_id=relation.project_id, gitlab_binding=context)
    return context


async def validate_flow_binding(session, *, node, execution, grant):
    from .accepted_node import accepted_node_contract

    context = await validate_product_execution(session, execution, grant)
    contract = await accepted_node_contract(session, node)
    connection = contract.node.repository_connection if contract is not None else None
    if (
        connection is None
        or connection.provider != "gitlab"
        or connection.instance != context["instance"]
        or connection.project_id != context["project_id"]
        or node.repository_connection != connection.model_dump(mode="json")
        or node.repository_identity != context["repo"]
        or node.provider_repository_id != context["project_id"]
        or contract.product_id != context["product_id"]
        or contract.project_id != context["adp_project_id"]
        or node.issue_ref not in {str(context["issue"]), "#" + str(context["issue"])}
        or execution.get("provider") != {"S": "gitlab"}
        or execution.get("provider_instance") != {"S": connection.instance}
    ):
        raise BootstrapRefusedError("GitLab flow repository assignment changed")
    return context
