"""Accepted runtime expectations resolved from engine observations, never worker prose."""

import hashlib
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select

from .accepted_node import accepted_node_contract, operational_revision_inputs
from .deployment_runtime_contract import DeploymentReceipt
from .developer_personas import operations_executor_enabled
from .models import OrchestrationAction, OrchestrationExecution
from .operations_workflow_evidence import CorrelatedWorkflowReceipt
from .run_reports import OrchestrationRunReport


async def operational_expectations(session, node, dispatch):
    if not operations_executor_enabled() or dispatch.get("conclusion_authority") != "evidence":
        return None
    contract = await accepted_node_contract(session, node)
    if contract is None or contract.node.executor is None or contract.node.executor.role != "operate":
        return None
    if any(not item.startswith("runtime_verified:") for item in contract.node.evidence_expectations):
        return None
    expectations = tuple(item.split(":", 1)[1] for item in contract.node.evidence_expectations if item.startswith("runtime_verified:"))
    if not expectations or contract.node.executor.persona not in {"operations", "agent-codex-operations"}:
        return None
    return contract, expectations


async def _assignment_version_preserved(session, node, *, fenced, in_force) -> bool:
    """Whether the plan version a run was fenced to still describes this node (#7821).

    Production shape (adp-tools-platform X05b, 2026-10-15): the operations worker
    completed at 15:39Z, an amendment that only dropped *another* story landed at
    15:59:00Z, and the results pass read the run at 15:59:22Z — the fenced version
    no longer equalled the in-force one, so the story was parked under
    ``operations_assignment_changed`` with nothing that could ever clear it. The
    execution store already answers this with the plan lineage (#7535): an accepted
    human amendment that left the node's execution definition and incoming edges
    untouched preserves its authority. The same proof is reused here, so an
    amendment that *did* change the story is still refused.
    """
    if type(fenced) is not int or fenced < 1:
        return False
    if fenced == in_force:
        return True
    from .plan_lineage import ancestor_plan
    from .repository import OrchestrationRepository

    plan = await OrchestrationRepository(session).get_accepted_plan(org_id=node.org_id, flow_id=node.flow_id)
    return plan is not None and await ancestor_plan(session, plan, fenced, node_id=node.id) is not None


async def observed_operations_evidence(session, node, dispatch, *, expected=None, observation=None):
    expected = expected or await operational_expectations(session, node, dispatch)
    if expected is None:
        return None, "evidence_missing"
    contract, components = expected
    report = await session.scalar(
        select(OrchestrationRunReport).where(OrchestrationRunReport.run_id == dispatch["run_id"]).execution_options(populate_existing=True)
    )
    if report is None or report.org_id != node.org_id or report.node_id != node.id or report.attempt != node.attempts:
        return None, "operations_report_missing"
    terminal = report.terminal_receipt or {}
    if terminal.get("outcome") != "complete" or terminal.get("run_id") != report.run_id or terminal.get("attempt") != report.attempt:
        return None, "operations_report_missing"
    metadata = report.dispatch_metadata.get("orchestration") or {}
    fences = report.dispatch_metadata.get("handoff_expect") or {}
    assignment_version = fences.get("accepted_plan_version")
    if (
        report.persona != contract.node.executor.persona
        or metadata.get("executor_role") != "operate"
        or contract.node.repository_identity not in (None, report.dispatch_metadata.get("source_ref", {}).get("repo"))
        or not await _assignment_version_preserved(session, node, fenced=assignment_version, in_force=contract.plan_version)
    ):
        return None, "operations_assignment_changed"
    # Everything the run wrote — its execution row, repair merges and receipts — is
    # keyed by the version it was dispatched under, which lineage has just verified
    # still describes this node (#7821).
    execution = await session.scalar(
        select(OrchestrationExecution).where(
            OrchestrationExecution.org_id == node.org_id,
            OrchestrationExecution.flow_id == node.flow_id,
            OrchestrationExecution.node_id == node.id,
            OrchestrationExecution.cycle == node.attempts,
            OrchestrationExecution.accepted_plan_version == assignment_version,
        )
    )
    if execution is None or execution.id != fences.get("execution_id"):
        return None, "evidence_missing"
    pins = operational_revision_inputs(contract)
    if pins is None or metadata.get("deployment_revisions") != pins:
        return None, "operations_assignment_changed"
    from .operations_repair import repair_revisions

    pins = await repair_revisions(
        session, node_id=node.id, org_id=node.org_id, plan_version=assignment_version, cycle=node.attempts, pins=pins, contract=contract
    )
    if pins is None:
        return None, "operations_assignment_changed"
    actions = (
        await session.scalars(
            select(OrchestrationAction).where(
                OrchestrationAction.org_id == node.org_id,
                OrchestrationAction.execution_id == execution.id,
                OrchestrationAction.status == "succeeded",
            )
        )
    ).all()
    verified_workflows = {
        action.operation_key for action in actions if action.kind == "deployment_workflow" and (action.detail or {}).get("runtime_verified") is True
    }
    observed = set()
    evidence_ids = set()
    for action in actions:
        raw = (action.detail or {}).get("deployment_receipt")
        if not isinstance(raw, dict):
            continue
        try:
            receipt = DeploymentReceipt.model_validate(raw)
        except ValidationError:
            continue
        if (
            action.kind != "deployment_verification"
            or action.receipt_ref != action.operation_key
            or receipt.org_id != node.org_id
            or receipt.flow_id != node.flow_id
            or receipt.node_id != node.id
            or receipt.cycle != node.attempts
            or receipt.execution_id != execution.id
            or receipt.accepted_plan_version != assignment_version
            or receipt.valid_until <= datetime.now(UTC)
            or receipt.claim_id != execution.claim_id
            or receipt.claim_generation != execution.claim_generation
            or contract.node.repository_identity not in (None, receipt.repo)
            or receipt.operation_key != action.operation_key
            or receipt.source_revision != pins["source_revision"]
            or receipt.delivery_complete is not True
            or not set(receipt.workflow_operation_keys).issubset(verified_workflows)
        ):
            continue
        observed.update(item.component for item in receipt.components)
        evidence_ids.add(str(action.id))
    workflows = {
        item.source.removeprefix("deployment_workflow:") for item in contract.node.required_inputs if item.source.startswith("deployment_workflow:")
    }
    for action in actions:
        if action.kind != "correlated_workflow_observation":
            continue
        raw = (action.detail or {}).get("correlated_workflow_receipt")
        if not isinstance(raw, dict):
            continue
        try:
            receipt = CorrelatedWorkflowReceipt.model_validate(raw)
        except ValidationError:
            continue
        if (
            receipt.org_id != node.org_id
            or receipt.flow_id != node.flow_id
            or receipt.node_id != node.id
            or receipt.execution_id != execution.id
            or receipt.cycle != node.attempts
            or receipt.accepted_plan_version != assignment_version
            or receipt.claim_id != execution.claim_id
            or receipt.claim_generation != execution.claim_generation
            or receipt.operation_key != action.operation_key
            or contract.node.repository_identity not in (None, receipt.repo)
            or receipt.source_revision != pins["source_revision"]
            or receipt.definition_revision != pins["definition_revision"]
            or receipt.workflow not in workflows
            or receipt.valid_until <= datetime.now(UTC)
            or action.receipt_ref != f"github/actions/runs/{receipt.run_id}/artifacts/{receipt.context_artifact_id}"
        ):
            continue
        evidence_ids.add(str(action.id))
    if not set(components).issubset(observed):
        return None, "evidence_missing"
    bounded_report = getattr(report, "operations_report_receipt", None)
    if (
        not isinstance(bounded_report, dict)
        or bounded_report.get("run_id") != report.run_id
        or bounded_report.get("attempt") != report.attempt
        or bounded_report.get("node_id") != node.id
        or bounded_report.get("recorded") is not True
        or bounded_report.get("receipt_id") != f"operations-report:{report.run_id}"
        or not isinstance(bounded_report.get("report"), str)
        or not 0 < len(bounded_report["report"].encode("utf-8")) <= 12000
        or bounded_report.get("sha256") != hashlib.sha256(bounded_report["report"].encode("utf-8")).hexdigest()
    ):
        return None, "operations_report_missing"
    if observation is not None:
        observation["evidence_ids"] = sorted([*evidence_ids, bounded_report["receipt_id"]])
    return report.run_id, ""
