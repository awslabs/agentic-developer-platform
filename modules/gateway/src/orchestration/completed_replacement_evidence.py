"""Historical authority for reviewing an attributed replacement after completion.

A superseded PR's terminal receipt proves exit and provenance, never approval of
its replacement. Used only by the owner preview/accept released-reviewer path.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import select

from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.grants import AUTHORITY_GATE_DECISION, AgentAction

from .continuation import digest
from .execution_state import BlockCode
from .models import OrchestrationAction, OrchestrationDecision, OrchestrationPullRequestBinding
from .protected_merge_recovery import terminal
from .protected_review_recovery import require
from .released_reviewer_evidence import action_snapshot, receipt_data
from .review_cycle import DISPATCH_KIND, CycleBlockedError


async def historical_authority(session, *, services, context, node, binding, run_id, generation, recovery_id=None, history_action_ids=None):
    from .plan_lineage import approval_authorizes_node
    from .review_cycle_dispatch import ACTOR, continuation_run_id, receipt_id

    actions = list(
        await session.scalars(
            select(OrchestrationAction)
            .where(OrchestrationAction.org_id == node.org_id, OrchestrationAction.execution_id == context.execution.id)
            .order_by(OrchestrationAction.created_at, OrchestrationAction.id)
            .execution_options(populate_existing=True)
            .limit(101)
        )
    )
    require(len(actions) <= 100, "review_history_limit")
    if recovery_id:
        require(
            isinstance(history_action_ids, list) and history_action_ids and len(set(history_action_ids)) == len(history_action_ids),
            "recovery_receipt_changed",
        )
    prior, successors = [], []
    for action in actions:
        if recovery_id and action.kind == DISPATCH_KIND and action.detail.get("developer_recovery_decision_id") == recovery_id:
            successors.append(action)
        elif recovery_id and action.id not in history_action_ids:
            code = action.detail.get("block_code")
            prefix = f"notify:block:{code}:{context.identity.cycle}:revision-"
            revision = action.operation_key.removeprefix(prefix)
            require(
                action.kind == "notify_execution_block"
                and action.status == "succeeded"
                and code in {block.value for block in BlockCode}
                and action.operation_key.startswith(prefix)
                and revision.isascii()
                and revision.isdecimal()
                and len(revision) <= 10
                and 0 < int(revision) <= context.execution.revision
                and action.receipt_ref,
                "pending_effect_requires_reconciliation",
            )
        else:
            require(action.status == "succeeded", "pending_effect_requires_reconciliation")
            prior.append(action)
    require(len(successors) <= 1, "released_reviewer_successor_changed")
    if recovery_id:
        require({a.id for a in prior} == set(history_action_ids), "recovery_receipt_changed")
    dispatches = [a for a in prior if a.kind == DISPATCH_KIND]
    require(dispatches and continuation_run_id(dispatches[-1].operation_key) == run_id, "released_reviewer_not_current")
    latest = dispatches[-1]
    previous = await session.get(OrchestrationPullRequestBinding, latest.detail.get("binding_id"), populate_existing=True)
    require(
        previous is not None
        and previous.id != binding.id
        and previous.state == "superseded"
        and previous.superseded_reason
        and binding.registered_by_kind == "human"
        and binding.recovery_reason
        and all(
            getattr(previous, k) == getattr(binding, k)
            for k in ("org_id", "flow_id", "node_id", "attempt", "repo", "installation_id", "provider_repository_id", "run_id", "accepted_scope")
        ),
        "attributed_replacement_changed",
    )
    dispatch = await session.get(OrchestrationDecision, receipt_id(latest.operation_key), populate_existing=True)
    saved = receipt_data(dispatch)
    envelope = saved.get("envelope") or {}
    expected = envelope.get("review_expect") or {}
    require(
        dispatch is not None
        and dispatch.org_id == node.org_id
        and dispatch.flow_id == node.flow_id
        and dispatch.node_id == node.id
        and dispatch.actor_kind == "service"
        and dispatch.actor_id == ACTOR
        and dispatch.kind == "agent_dispatched"
        and saved.get("run_id") == run_id
        and saved.get("operation_key") == latest.operation_key
        and saved.get("execution_id") == context.execution.id
        and saved.get("claim_generation") == generation
        and saved.get("accepted_plan_version") == context.identity.accepted_plan_version
        and saved.get("action") == latest.detail.get("action")
        and saved.get("action") in {"review", "repair"}
        and envelope.get("message_id") == run_id
        and envelope.get("persona") == "agent-codex-reviewer"
        and all(
            expected.get(k) == v
            for k, v in dict(
                org_id=node.org_id,
                flow_id=node.flow_id,
                node_id=node.id,
                cycle=node.attempts,
                execution_id=context.execution.id,
                claim_id=context.identity.claim_id,
                claim_generation=generation,
                accepted_plan_version=context.identity.accepted_plan_version,
                author_run_id=binding.run_id,
                repo=previous.repo,
                pr_number=previous.pr_number,
                provider_repository_id=previous.provider_repository_id,
                provider_pr_node_id=previous.provider_pr_node_id,
                expected_head_sha=latest.detail.get("head_sha"),
            ).items()
        ),
        "replacement_dispatch_changed",
    )
    proof = await terminal(services, node=node, binding=previous, request=SimpleNamespace(expected_run_id=run_id), dispatch=saved)
    require(dispatch.created_at <= datetime.fromisoformat(proof["terminal_recorded_at"]), "replacement_terminal_precedes_dispatch")
    metadata = saved.get("execution_metadata")
    require(
        isinstance(metadata, dict)
        and metadata.get("orchestration_node_id") == {"S": node.id}
        and metadata.get("orchestration_node_attempt") == {"N": str(node.attempts)}
        and metadata.get("orchestration_continuation_receipt") == {"S": dispatch.id},
        "replacement_dispatch_changed",
    )
    raw = await services.protected(node.org_id, run_id)
    require(
        digest(raw) == proof["terminal_digest"]
        and raw.get("envelope_digest") == {"S": envelope_digest(envelope)}
        and all(raw.get(k) == v for k, v in metadata.items())
        and raw.get("flow_id") == {"S": node.flow_id},
        "replacement_terminal_changed",
    )
    try:
        grant = await asyncio.to_thread(
            services.writer.store.live_grant,
            invocation_id=run_id,
            tenant_id=node.org_id,
            attempt=int(raw["current_attempt"]["N"]),
            now=datetime.now(UTC),
        )
        await services.retry_parent(node.org_id, raw, grant)
    except (BootstrapRefusedError, KeyError, TypeError, ValueError):
        raise CycleBlockedError("replacement_grant_unverified") from None
    require(
        grant.flow_id == node.flow_id
        and grant.authority.kind == AUTHORITY_GATE_DECISION
        and grant.authority.reference_id == saved.get("authority_reference_id")
        and binding.repo in grant.repo_scope
        and AgentAction.MONITOR in grant.allowed_actions
        and await approval_authorizes_node(
            session, org_id=node.org_id, flow_id=node.flow_id, node_id=node.id, decision_id=grant.authority.reference_id
        ),
        "replacement_grant_changed",
    )
    evidence = dict(
        completed_replacement=True,
        prior_run_id=run_id,
        prior_action_id=latest.id,
        prior_operation_key=latest.operation_key,
        prior_dispatch_receipt_id=dispatch.id,
        prior_dispatch_digest=digest(saved),
        terminal_digest=proof["terminal_digest"],
        terminal_recorded_at=proof["terminal_recorded_at"],
        grant_digest=digest(services.writer.store._grant_item(grant)),
        previous_binding_digest=digest(
            {k: getattr(previous, k) for k in ("id", "revision", "state", "superseded_reason", "head_sha", "accepted_scope")}
        ),
        history_action_ids=[a.id for a in prior],
        history_digest=digest([action_snapshot(a) for a in prior]),
        author_run_id=binding.run_id,
        source_run_id=binding.run_id,
        source_actor_id=grant.authority.human_id,
        findings=[],
        review_artifact=None,
    )
    return raw, grant, evidence, prior


async def verify_stall_snapshot(session, snapshot):
    if snapshot is None:
        return
    row = await session.get(OrchestrationDecision, snapshot["decision_id"], populate_existing=True)
    require(
        row is not None
        and digest(
            {
                key: getattr(row, key)
                for key in (
                    "id",
                    "org_id",
                    "flow_id",
                    "node_id",
                    "kind",
                    "actor_id",
                    "actor_kind",
                    "actor_role",
                    "from_state",
                    "to_state",
                    "reason",
                    "rejection_reason",
                )
            }
            | {"created_at": row.created_at.isoformat()}
        )
        == snapshot["decision_digest"],
        "replacement_stall_changed",
    )
