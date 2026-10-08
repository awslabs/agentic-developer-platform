"""Resolve executable node metadata from the immutable accepted plan."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .compile import address_of
from .execution_policy import ExecutionPolicy
from .models import NodeState, OrchestrationNode
from .proposal import NamedInputPrerequisite, ProposedNode
from .repository import OrchestrationRepository


@dataclass(frozen=True)
class AcceptedNodeContract:
    plan_version: int
    node: ProposedNode
    environment_connection_ids: frozenset[str]
    repository_ids: frozenset[str]


async def accepted_node_contract(session: AsyncSession, node: OrchestrationNode) -> AcceptedNodeContract | None:
    repo = OrchestrationRepository(session)
    flow = await repo.get_flow(org_id=node.org_id, flow_id=node.flow_id)
    plan = await repo.get_accepted_plan(org_id=node.org_id, flow_id=node.flow_id)
    if flow is None or plan is None:
        return None
    document = plan.plan_document or {}
    address = address_of(flow.slug, node)
    matches = [item for item in document.get("nodes", []) if isinstance(item, dict) and item.get("address") == address]
    if len(matches) != 1:
        return None
    try:
        accepted_node = ProposedNode.model_validate(matches[0])
    except ValueError:
        return None
    raw_policy = document.get("execution_policy")
    try:
        policy = ExecutionPolicy.model_validate(raw_policy) if raw_policy is not None else None
    except ValueError:
        policy = None
    return AcceptedNodeContract(
        plan_version=plan.version,
        node=accepted_node,
        environment_connection_ids=frozenset(policy.environment_connection_ids if policy is not None else []),
        repository_ids=frozenset(policy.repository_ids if policy is not None else []),
    )


async def unresolved_required_inputs(session: AsyncSession, node: OrchestrationNode) -> list[NamedInputPrerequisite]:
    contract = await accepted_node_contract(session, node)
    if contract is None:
        return []
    unresolved = []
    rows = None
    for item in contract.node.required_inputs:
        source = item.source.strip()
        if source.startswith(("environment:", "environment_connection:")):
            connection_id = source.split(":", 1)[1]
            available = connection_id in contract.environment_connection_ids
        elif source.startswith("repository:"):
            repository = source.split(":", 1)[1]
            available = repository in contract.repository_ids or repository == contract.node.repository_identity
        elif source.startswith("node:"):
            address = source.split(":", 1)[1]
            if rows is None:
                repo = OrchestrationRepository(session)
                flow = await repo.get_flow(org_id=node.org_id, flow_id=node.flow_id)
                states = await session.execute(
                    select(OrchestrationNode.epic_ref, OrchestrationNode.wave_ref, OrchestrationNode.node_ref, OrchestrationNode.state).where(
                        OrchestrationNode.org_id == node.org_id, OrchestrationNode.flow_id == node.flow_id
                    )
                )
                rows = {address_of(flow.slug, row): row.state for row in states} if flow else {}
            available = rows.get(address) == NodeState.PASSED.value
        else:
            available = False
        if not available:
            unresolved.append(item)
    return unresolved
