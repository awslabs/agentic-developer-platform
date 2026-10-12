"""Verify narrowly scoped amendments without rewriting worker assignment identities.

Only human-accepted dependency amendments can bridge versions. Each hop must
preserve every non-edge field and every prerequisite in the protected wave.
Ordinary replacement/append plans still invalidate old execution authority.
"""

import json

from sqlalchemy import select

from .continuation import digest
from .models import OrchestrationAcceptedPlan, OrchestrationDecision, OrchestrationExecution, OrchestrationNode
from .proposal import split_address

CONTRACT = "paused-wave-dependencies/v1"
MAX_HOPS = 100


def edge_set(document):
    return {(e["from_address"], e["to_address"]) for e in document["edges"]}


def wave(address):
    return tuple(split_address(address)[1:3])


async def ancestor_plan(session, plan, version, *, node_id=None):
    """Return the exact earlier plan only through verified preservation receipts."""
    if plan is None or type(version) is not int or version < 1 or version > plan.version:
        return None
    if plan.version == version:
        return plan  # Existing callers already enforce their node/tenant binding.
    protected = None
    if node_id is not None:
        node = await session.get(OrchestrationNode, node_id)
        if node is None or node.org_id != plan.org_id or node.flow_id != plan.flow_id:
            return None
        protected = (node.epic_ref, node.wave_ref)
    for _ in range(MAX_HOPS + 1):
        if plan.version == version:
            return plan
        marker = plan.plan_document.get("execution_continuation") if isinstance(plan.plan_document, dict) else None
        if (
            not plan.accepted_by_decision_id
            or not isinstance(marker, dict)
            or marker.get("mode") != "shared_worker_role"
            or marker.get("delivery_mode") != "code_only"
        ):
            # Not a paused-wave receipt. An ordinary human amendment still keeps
            # this node's execution authority when it left the node's execution
            # definition and prerequisites untouched (#7535).
            base = await _node_preserving_hop(session, plan, node_id=node_id)
            if base is None:
                return None
            plan = base
            continue
        receipt = await session.get(OrchestrationDecision, plan.accepted_by_decision_id)
        try:
            data = json.loads(receipt.reason) if receipt else {}
            if (
                receipt is None
                or receipt.org_id != plan.org_id
                or receipt.flow_id != plan.flow_id
                or receipt.kind != "plan_amended"
                or receipt.actor_kind != "human"
                or not receipt.actor_id
                or data.get("contract") != CONTRACT
                or data.get("plan_version") != plan.version
                or data.get("plan_hash") != plan.plan_hash
                or plan.plan_hash != digest(plan.plan_document)
                or receipt.actor_id != plan.plan_document["execution_policy"]["principal_id"]
            ):
                return None
            base = await session.get(OrchestrationAcceptedPlan, data["base_plan_id"])
            if (
                base is None
                or base.org_id != plan.org_id
                or base.flow_id != plan.flow_id
                or base.version != plan.version - 1
                or base.version != data["base_plan_version"]
                or base.plan_hash != data["base_plan_hash"]
                or base.plan_hash != digest(base.plan_document)
                or base.superseded_at is None
            ):
                return None
            before, after = base.plan_document, plan.plan_document
            if {k: v for k, v in before.items() if k != "edges"} != {k: v for k, v in after.items() if k != "edges"}:
                return None
            changes = edge_set(before) ^ edge_set(after)
            changed_waves = {wave(target) for _, target in changes}
            if not changes or changed_waves != {tuple(w) for w in data["changed_waves"]}:
                return None
            frozen = {tuple(w) for w in data["frozen_waves"]}
            if changed_waves & frozen or (protected is not None and protected not in frozen):
                return None
            plan = base
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
    return None


async def _node_preserving_hop(session, plan, *, node_id):
    """The base of `plan` when the amendment that produced `plan` preserved `node_id`.

    `amend_plan` refuses to change a started node's execution definition or its
    incoming edges, so an accepted amendment is itself the proof that such a node's
    assignment carried over. Without this hop every ordinary amendment (a new
    gate, a re-pinned evaluation, a budget change) stranded every in-flight
    execution of a protected flow behind `authority_unverifiable` (#7535). The
    rule is deliberately narrow: one human `plan_amended` hop at a time, the node
    present on both sides with identical definition and prerequisites.
    """
    if node_id is None or not plan.accepted_by_decision_id:
        return None
    from .amend import _execution_definition
    from .models import OrchestrationFlow

    receipt = await session.get(OrchestrationDecision, plan.accepted_by_decision_id)
    if (
        receipt is None
        or receipt.org_id != plan.org_id
        or receipt.flow_id != plan.flow_id
        or receipt.kind != "plan_amended"
        or receipt.actor_kind != "human"
        or not receipt.actor_id
    ):
        return None
    base = await session.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.org_id == plan.org_id,
            OrchestrationAcceptedPlan.flow_id == plan.flow_id,
            OrchestrationAcceptedPlan.version == plan.version - 1,
        )
    )
    if base is None or base.superseded_at is None or not isinstance(base.plan_document, dict) or not isinstance(plan.plan_document, dict):
        return None
    node = await session.get(OrchestrationNode, node_id)
    flow = await session.get(OrchestrationFlow, plan.flow_id) if node is not None else None
    if node is None or flow is None or node.org_id != plan.org_id or node.flow_id != plan.flow_id:
        return None
    address = f"{flow.slug}/{node.epic_ref}/{node.wave_ref}/{node.node_ref}"
    try:
        before = [item for item in base.plan_document.get("nodes", []) if item.get("address") == address]
        after = [item for item in plan.plan_document.get("nodes", []) if item.get("address") == address]
        if len(before) != 1 or len(after) != 1:
            return None
        if _execution_definition(before[0]) != _execution_definition(after[0]):
            return None
        if before[0].get("kind") != after[0].get("kind") or before[0].get("issue_ref") != after[0].get("issue_ref"):
            return None
        incoming_before = {source for source, target in edge_set(base.plan_document) if target == address}
        incoming_after = {source for source, target in edge_set(plan.plan_document) if target == address}
        if incoming_before != incoming_after:
            return None
    except (KeyError, TypeError, AttributeError):
        return None
    return base


async def approval_authorizes_node(session, *, org_id, flow_id, node_id, decision_id):
    """Whether the approval `decision_id` still authorizes `node_id`'s dispatch.

    A dispatch records the human approval in force when it was published. Every
    later amendment adds a newer approval, so "is this the latest approval" is
    the wrong question for work already in flight: the right one is whether the
    plan that approval accepted is still in this node's preserved lineage (#7535).
    """
    if not decision_id:
        return False
    current = await session.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.org_id == org_id,
            OrchestrationAcceptedPlan.flow_id == flow_id,
            OrchestrationAcceptedPlan.superseded_at.is_(None),
        )
    )
    if current is None:
        return False
    if current.accepted_by_decision_id == decision_id:
        return True
    approved = await session.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.org_id == org_id,
            OrchestrationAcceptedPlan.flow_id == flow_id,
            OrchestrationAcceptedPlan.accepted_by_decision_id == decision_id,
        )
    )
    if approved is None:
        # A gate approval roots dispatches too (#5128); it accepts no plan of its
        # own, so the plan it authorized is the one in force when it was recorded.
        from .genesis import APPROVAL_DECISION_KINDS

        decision = await session.get(OrchestrationDecision, decision_id)
        if (
            decision is None
            or decision.org_id != org_id
            or decision.flow_id != flow_id
            or decision.kind not in APPROVAL_DECISION_KINDS
            or decision.created_at is None
        ):
            return False
        approved = await session.scalar(
            select(OrchestrationAcceptedPlan)
            .where(
                OrchestrationAcceptedPlan.org_id == org_id,
                OrchestrationAcceptedPlan.flow_id == flow_id,
                OrchestrationAcceptedPlan.created_at <= decision.created_at,
            )
            .order_by(OrchestrationAcceptedPlan.version.desc())
            .limit(1)
        )
        if approved is None:
            return False
    return await ancestor_plan(session, current, approved.version, node_id=node_id) is not None


async def execution_plan_matches(session, *, org_id, flow_id, node_id, version, current_version=None):
    # Common path stays cheap. The caller obtained current_version from the
    # current accepted plan, never from worker-supplied metadata.
    if current_version is not None and current_version == version:
        return True
    plan = await session.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.org_id == org_id,
            OrchestrationAcceptedPlan.flow_id == flow_id,
            OrchestrationAcceptedPlan.superseded_at.is_(None),
        )
    )
    return await ancestor_plan(session, plan, version, node_id=node_id) is not None


async def receipt_plan(session, plan, data, *, node_id=None):
    """Keep the receipt's original hash/version checks, after proving lineage."""
    original = await ancestor_plan(session, plan, data.get("plan_version"), node_id=node_id)
    if original is None or original.plan_hash != data.get("plan_hash"):
        return None
    if "plan_id" in data and original.id != data["plan_id"]:
        return None
    return original


async def preserved_execution_pairs(session, *, org_id, flow_ids=None):
    """Bounded, verified facts for both SQL rollups and individual stage cards."""
    execution, plan = OrchestrationExecution, OrchestrationAcceptedPlan
    query = (
        select(execution, plan, OrchestrationNode)
        .join(
            plan,
            (plan.org_id == execution.org_id) & (plan.flow_id == execution.flow_id),
        )
        .join(OrchestrationNode, (OrchestrationNode.id == execution.node_id) & (OrchestrationNode.attempts == execution.cycle))
        .where(plan.org_id == org_id, plan.superseded_at.is_(None), execution.accepted_plan_version != plan.version)
    )
    if flow_ids is not None:
        query = query.where(plan.flow_id.in_(flow_ids))
    records = list(await session.execute(query.limit(1001)))
    if len(records) > 1000:
        return []  # Display never supplies authority; fail closed on excess history.
    if not records:
        return []
    # Keep strong references to the chain in the identity map so verification
    # below does not issue a query per node/hop on a page of amended flows.
    lineage = list(
        await session.execute(
            select(plan, OrchestrationDecision)
            .outerjoin(OrchestrationDecision, OrchestrationDecision.id == plan.accepted_by_decision_id)
            .where(plan.org_id == org_id, plan.flow_id.in_({p.flow_id for _, p, _ in records}))
            .limit(10001)
        )
    )
    if len(lineage) > 10000:
        return []
    return [
        (e.node_id, e.accepted_plan_version)
        for e, p, _ in records
        if await ancestor_plan(session, p, e.accepted_plan_version, node_id=e.node_id) is not None
    ]
