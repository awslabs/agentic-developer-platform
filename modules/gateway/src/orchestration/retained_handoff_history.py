"""Prove an obsolete handoff from an already-consumed retained-work recovery.

This narrow legacy path requires consumption inside the original preview window.
Renewed dispatches need their own historical renewal proof and fail closed here.
The expired receipt is history, never authority for the new reviewer.
"""

from dataclasses import replace
from datetime import datetime

from .continuation import digest
from .handoff import handoff_receipt_ref
from .models import OrchestrationDecision
from .policy_identity import same_human_principal
from .protected_review_recovery import require
from .released_reviewer_evidence import receipt_data
from .review_cycle import DISPATCH_KIND, CycleBlockedError
from .review_cycle_dispatch import ACTOR, receipt_id


def decision_snapshot(row):
    return digest(
        {
            k: getattr(row, k)
            for k in ("id", "org_id", "flow_id", "node_id", "kind", "actor_id", "actor_kind", "actor_role", "from_state", "to_state", "reason")
        }
        | {"created_at": row.created_at.isoformat()}
    )


async def historical_handoff(session, *, context, node, binding, source_actor_id, actions, raw, generation):
    if raw is None:
        return None
    from .retained_work_recovery import CONTRACT, KIND

    code = "replacement_historical_handoff_unverified"
    require(generation > 1, code)
    expected_ref = handoff_receipt_ref(replace(context.identity, claim_generation=generation - 1), context.execution.id)
    require(raw == expected_ref, code)
    linked = [a for a in actions if a.kind == DISPATCH_KIND and a.detail.get("developer_recovery_decision_id")]
    require(len(linked) == 1, code)
    action = linked[0]
    row = await session.get(OrchestrationDecision, action.detail["developer_recovery_decision_id"], populate_existing=True)
    data = receipt_data(row)
    dispatch = await session.get(OrchestrationDecision, receipt_id(action.operation_key), populate_existing=True)
    saved = receipt_data(dispatch)
    try:
        expires = datetime.fromisoformat(data["expires_at"])
        require(expires.tzinfo is not None, code)
    except (KeyError, TypeError, ValueError):
        raise CycleBlockedError(code) from None
    require(
        row is not None
        and row.kind == KIND
        and row.actor_kind == "human"
        and row.actor_role in {"owner", "org_admin", "platform_admin"}
        and row.from_state == "failed"
        and row.to_state == "running"
        and row.org_id == node.org_id
        and row.flow_id == node.flow_id
        and row.node_id == node.id
        and digest({k: v for k, v in data.items() if k not in {"snapshot", "reason"}}) == data.get("snapshot")
        and all(
            data.get(k) == v
            for k, v in dict(
                contract=CONTRACT,
                org_id=node.org_id,
                flow_id=node.flow_id,
                node_id=node.id,
                execution_id=context.execution.id,
                attempt=node.attempts,
                accepted_plan_version=context.identity.accepted_plan_version,
                claim_id=context.identity.claim_id,
                prior_claim_generation=generation - 1,
                claim_generation=generation,
                handoff_receipt_ref=raw,
                prior_run_id=binding.run_id,
                source_run_id=action.detail.get("source_run_id"),
                repo=binding.repo,
                installation_id=binding.installation_id,
                provider_repository_id=binding.provider_repository_id,
                accepted_scope=binding.accepted_scope,
                binding_id=action.detail.get("binding_id"),
                binding_revision=action.detail.get("binding_revision"),
                pr_number=action.detail.get("pr_number"),
                provider_pr_node_id=action.detail.get("provider_pr_node_id"),
                head_sha=action.detail.get("head_sha"),
            ).items()
        )
        and bool(data.get("source_run_id"))
        and action.status == "succeeded"
        and action.detail.get("action") == "review"
        and dispatch is not None
        and dispatch.org_id == node.org_id
        and dispatch.flow_id == node.flow_id
        and dispatch.node_id == node.id
        and dispatch.kind == "agent_dispatched"
        and dispatch.actor_kind == "service"
        and dispatch.actor_id == ACTOR
        and saved.get("developer_recovery_decision_id") == row.id
        and saved.get("operation_key") == action.operation_key
        and saved.get("execution_id") == context.execution.id
        and saved.get("claim_generation") == generation
        and saved.get("accepted_plan_version") == context.identity.accepted_plan_version
        and saved.get("action") == "review"
        and row.created_at <= dispatch.created_at <= expires,
        code,
    )
    require(await same_human_principal(session, org_id=node.org_id, recorded_id=row.actor_id, current_id=source_actor_id), code)
    return dict(
        receipt_ref=raw, decision_id=row.id, decision_digest=decision_snapshot(row), action_id=action.id, dispatch_digest=decision_snapshot(dispatch)
    )
