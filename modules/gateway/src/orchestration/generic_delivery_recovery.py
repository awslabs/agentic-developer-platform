"""Reconcile a failed workflow without accepting its deployment as successful."""

from sqlalchemy import select

from .delivery_contract import TERMINAL_WORKFLOW_FAILURES
from .environment_leases import LeaseHolder, LeaseOutcomeKind, ReleaseReason, release_lease
from .models import OrchestrationAction, OrchestrationExecution, OrchestrationNode
from .review_cycle import CycleBlockedError


async def reconcile_failed_dispatch(session, *, binding, issued, context_action_id, raw_run, context):
    """Called after provider identity, pinned workflow and context authentication."""
    if raw_run.get("status") != "completed" or raw_run.get("conclusion") not in TERMINAL_WORKFLOW_FAILURES:
        return False
    delivery = issued.delivery_contract
    observation = await session.get(OrchestrationAction, context_action_id)
    if observation is None or observation.org_id != binding.org_id or observation.kind != "correlated_workflow_observation":
        return False
    row = await session.scalar(select(OrchestrationExecution).where(OrchestrationExecution.id == observation.execution_id).with_for_update())
    node = await session.get(OrchestrationNode, issued.node_id)
    receipt = (observation.detail or {}).get("correlated_workflow_receipt", {})
    if (
        row is None
        or node is None
        or delivery is None
        or row.org_id != binding.org_id
        or row.node_id != node.id
        or node.org_id != binding.org_id
        or row.cycle != node.attempts
        or row.accepted_plan_version != issued.plan_version
        or row.status in {"concluded", "superseded"}
        or observation.status != "succeeded"
        or receipt.get("claim_id") != row.claim_id
        or receipt.get("claim_generation") != row.claim_generation
        or receipt.get("run_id") != raw_run["id"]
        or receipt.get("run_attempt") != raw_run["run_attempt"]
        or receipt.get("repo") != binding.repo
        or context.repository_id != binding.provider_repository_id
        or context.run_id != raw_run["id"]
        or context.run_attempt != raw_run["run_attempt"]
        or context.inputs.get("adp_contract_digest") != delivery.digest
    ):
        return False
    actions = await session.scalars(
        select(OrchestrationAction).where(
            OrchestrationAction.org_id == binding.org_id,
            OrchestrationAction.execution_id == row.id,
            OrchestrationAction.kind == "delivery_workflow_dispatch",
        )
    )
    matches = []
    for action in actions:
        saved = action.detail or {}
        target = saved.get("target", {})
        if (
            saved.get("correlation") == context.correlation
            and saved.get("workflow") == context.workflow_path
            and saved.get("source_revision") == context.source_revision
            and saved.get("contract_digest") == delivery.digest
            and all(target.get(key) == getattr(context, key) for key in ("account_id", "region", "resource_kind", "resource_id"))
            and (
                saved.get("run_id") is None
                and context.run_attempt == 1
                or saved.get("run_id") == context.run_id
                and saved.get("run_attempt") == context.run_attempt - 1
            )
        ):
            matches.append(action)
    if len(matches) != 1:
        return False
    action = matches[0]
    terminal = {"run_id": context.run_id, "run_attempt": context.run_attempt, "conclusion": raw_run["conclusion"]}
    if (action.detail or {}).get("terminal_run") == terminal:
        return True
    from .deployment_manifest import PhysicalTarget, TargetEvidence

    saved_target = action.detail["target"]
    target = PhysicalTarget(**{**saved_target, "evidence": TargetEvidence(**saved_target["evidence"])})
    released = await release_lease(
        session,
        canonical_target_key=target.canonical_key,
        holder=LeaseHolder(binding.org_id, f"delivery:{row.id}", row.claim_generation),
        reason=ReleaseReason.FAILED,
        terminal_evidence=f"github/actions/runs/{context.run_id}/attempts/{context.run_attempt}",
    )
    if released.kind is not LeaseOutcomeKind.APPLIED:
        raise CycleBlockedError("delivery_target_lease_changed")
    # The dispatch is confirmed. Deployment verification remains failed.
    action.status = "succeeded"
    action.detail = {**action.detail, "terminal_run": terminal}
    return True
