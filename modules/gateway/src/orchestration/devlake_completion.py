"""Read the engine's accepted closure evidence without inventing a GitHub verdict."""

import hashlib
import json

from sqlalchemy import select

from .evaluation_acceptance import accepted_contract
from .evaluation_authority import evaluation_inputs
from .evaluation_plan import accepted_evaluation
from .models import OrchestrationDecision
from .repository_evaluation import receipt_model
from .repository_evaluation_contract import canonical
from .repository_evaluation_diagnostics import ACTOR


async def read_machine_verdict(session, node, *, decision_id, plan_hash, selected, verify_artifact=None):
    if node.kind != "eval" or node.state != "passed" or node.attempts < 1:
        raise ValueError("closure evaluation has not passed")
    accepted = await accepted_evaluation(session, node)
    if accepted is None:
        raise ValueError("accepted closure evaluation is unavailable")
    plan, specification, _ = accepted
    if (
        plan.plan_hash != plan_hash
        or specification.evidence_schema != "repository-evaluation/v1"
        or specification.acceptance_mode != "machine"
        or len(specification.workflows) != 1
    ):
        raise ValueError("accepted closure definition or inventory differs")
    accepted_workflow = specification.workflows[0]
    if (
        accepted_workflow.criterion_id != "closure.workflow"
        or accepted_workflow.path != ".github/workflows/insights-poc-finalize.yml"
        or "finalize" not in accepted_workflow.required_jobs
        or len(accepted_workflow.artifacts) != 1
    ):
        raise ValueError("accepted closure workflow differs")
    accepted_ids = [
        predicate.criterion_id for workflow in specification.workflows for artifact in workflow.artifacts for predicate in artifact.predicates
    ]
    if len(accepted_ids) != 25 or len(set(accepted_ids)) != 25:
        raise ValueError("accepted native closure predicates differ")
    approval = await accepted_contract(session, node=node, plan=plan)
    inputs, _ = await evaluation_inputs(session, org_id=node.org_id, flow_id=node.flow_id)
    if (
        inputs.plan_version != plan.version
        or specification.runner.repository not in inputs.policy.repository_ids
        or (approval is not None and approval[1] != specification)
    ):
        raise ValueError("accepted closure evaluation authority differs")
    policy = approval[2] if approval is not None else inputs.policy
    approval_id = approval[0].id if approval is not None else None
    decision = await session.scalar(
        select(OrchestrationDecision).where(
            OrchestrationDecision.id == decision_id,
            OrchestrationDecision.org_id == node.org_id,
            OrchestrationDecision.flow_id == node.flow_id,
            OrchestrationDecision.node_id == node.id,
            OrchestrationDecision.kind == "result_observed",
            OrchestrationDecision.actor_id == ACTOR,
            OrchestrationDecision.actor_kind == "service",
        )
    )
    try:
        payload = json.loads(decision.reason) if decision is not None and len(decision.reason or "") <= 512 * 1024 else None
        if not isinstance(payload, dict) or payload.get("action") != "repository_evaluation":
            raise ValueError("protected closure verdict is missing")
        receipt = receipt_model(specification).model_validate(payload.get("receipt"))
    except (TypeError, ValueError) as error:
        raise ValueError("protected closure verdict is missing or invalid") from error
    if (
        decision.id != decision_id
        or not receipt.mandatory_passed
        or receipt.cycle != node.attempts
        or receipt.acceptance_decision_id != approval_id
        or receipt.evaluation_policy_hash != policy.policy_hash
        or receipt.harness_sha256 != specification.runner.harness_sha256
        or (receipt.org_id, receipt.flow_id, receipt.node_id) != (node.org_id, node.flow_id, node.id)
        or (receipt.accepted_plan_version, receipt.accepted_plan_hash) != (plan.version, plan.plan_hash)
        or receipt.specification_hash != hashlib.sha256(canonical(specification.model_dump(mode="json")).encode()).hexdigest()
        or len(receipt.workflows) != 1
    ):
        raise ValueError("protected closure verdict differs from current evaluation")
    workflow = receipt.workflows[0]
    if (
        not isinstance(selected, dict)
        or any(
            getattr(workflow, key) != selected.get(key)
            for key in (
                "workflow_path",
                "source_revision",
                "definition_revision",
                "run_id",
                "run_attempt",
            )
        )
        or workflow.workflow_path != ".github/workflows/insights-poc-finalize.yml"
        or workflow.criterion_id != accepted_workflow.criterion_id
        or len(workflow.criteria) != len(accepted_ids)
        or len(workflow.jobs) != 1
        or workflow.jobs[0].name != "finalize"
        or len(workflow.artifacts) != 1
        or workflow.artifacts[0].name != accepted_workflow.artifacts[0].name.format(run_id=workflow.run_id, run_attempt=workflow.run_attempt)
        or workflow.artifacts[0].path != accepted_workflow.artifacts[0].path
        or workflow.artifacts[0].artifact_id is None
        or {item.criterion_id for item in workflow.criteria} != set(accepted_ids)
        or not all(item.passed for item in workflow.criteria)
    ):
        raise ValueError("protected closure run or native predicates differ from acceptance")
    if verify_artifact is not None:
        await verify_artifact(specification.runner, workflow.artifacts[0])
    return {
        "scope": "native-machine-evaluation",
        "phase": "closure",
        "status": "passed",
        "decision_id": decision.id,
        "plan_hash": plan.plan_hash,
        "accepted_plan_version": plan.version,
        "cycle": receipt.cycle,
        "receipt_sha256": hashlib.sha256(canonical(payload["receipt"]).encode()).hexdigest(),
    }
