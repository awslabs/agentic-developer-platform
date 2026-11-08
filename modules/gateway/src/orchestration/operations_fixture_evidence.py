"""Bounded, non-authorizing readback of an operations fixture's action chain."""

import hashlib
import json
import re
from datetime import datetime

from boto3.dynamodb.types import TypeDeserializer
from fastapi import HTTPException
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.agentauth.store import AuthorityStoreError

from .dispatch_pass import attempt_run_id
from .execution_read import _safe_ref
from .execution_state import ActionStatus
from .models import OrchestrationAction, OrchestrationDecision, OrchestrationEdge, OrchestrationExecution, OrchestrationNode
from .operations_continuation_authority import KIND as CONTINUATION_KIND
from .operations_continuation_authority import report_digest
from .run_reports import OrchestrationRunReport

FIELDS = {
    "operations_task": ("repair_cycle",),
    "operations_repair_pr": ("pull_number", "head", "base", "checks_verified", "repair_cycle"),
    "operations_repair_merge": ("pull_number", "head", "merge_sha", "before_source_revision", "before_definition_revision"),
    "operations_native_release_dispatch": ("workflow", "source_revision", "definition_revision", "dispatch_revision"),
    "operations_continuation_deploy": ("workflow", "native_retry"),
    "correlated_workflow_observation": ("run_id", "run_attempt", "source_revision"),
    "deployment_verification": ("source_revision",),
    "deployment_workflow": ("runtime_verified",),
}
SHAS = frozenset(
    ("head", "merge_sha", "before_source_revision", "before_definition_revision", "source_revision", "definition_revision", "dispatch_revision")
)


def _safe_field(field, value):
    if field in SHAS:
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None
    if field in ("pull_number", "repair_cycle", "run_attempt"):
        return value if type(value) is int and 1 <= value <= 1000000000 else None
    if field in ("checks_verified", "native_retry", "runtime_verified"):
        return value if type(value) is bool else None
    if field == "run_id":
        return value if type(value) is int and 1 <= value <= 9999999999999999999 else None
    if field == "workflow":
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\-/]{1,100}", value) and ".." not in value else None
    if field == "base":
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\-/]{1,100}", value) and ".." not in value else None
    return None


def _project(action):
    detail = action.detail if isinstance(action.detail, dict) else {}
    if action.kind == "correlated_workflow_observation":
        detail = detail.get("correlated_workflow_receipt")
    elif action.kind == "deployment_verification":
        detail = detail.get("deployment_receipt")
    detail = detail if isinstance(detail, dict) else {}
    fields = {key: safe for key in FIELDS[action.kind] if (safe := _safe_field(key, detail.get(key))) is not None}
    if action.kind == "operations_native_release_dispatch":
        correlation = detail.get("correlation")
        if isinstance(correlation, str) and re.fullmatch(r"orch:[0-9a-f-]{36}", correlation):
            fields["invocation_sha256"] = hashlib.sha256(correlation.encode()).hexdigest()
        job = detail.get("release_job")
        if isinstance(job, dict):
            for name in ("run_id", "run_attempt"):
                value = job.get(name)
                if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
                    fields["release_" + name] = int(value)
    if action.kind == "operations_task":
        stage = re.fullmatch(r"operations-task:([1-9][0-9]{0,2}):(diagnose|repair|test|publish|deploy|verify)", action.operation_key)
        if stage is not None and detail.get("repair_cycle") == int(stage[1]) and detail.get("state") in ("open", "in_progress", "done", "blocked"):
            fields.update(stage=stage[2], state=detail["state"])
            diagnosis = detail.get("diagnosis_code")
            if isinstance(diagnosis, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", diagnosis):
                fields["diagnosis_code"] = diagnosis
    if action.kind == "operations_repair_merge" and isinstance(detail.get("run_id"), str) and len(detail["run_id"]) <= 100:
        fields["invocation_sha256"] = hashlib.sha256(detail["run_id"].encode()).hexdigest()
    return {
        "kind": action.kind,
        "status": action.status,
        "attempt": action.attempt,
        "receipt_ref": _safe_ref(action.receipt_ref),
        "created_at": action.created_at.isoformat() if action.created_at else None,
        "observed_at": action.observed_at.isoformat() if action.observed_at else None,
        "fields": fields,
    }


async def _continuation(db, *, org_id, flow_id, node_id, execution):
    report = await db.get(OrchestrationRunReport, attempt_run_id(node_id, execution.cycle))
    if (
        report is None
        or report.org_id != org_id
        or report.flow_id != flow_id
        or report.node_id != node_id
        or report.attempt != execution.cycle
        or report.terminal_receipt is None
    ):
        return None
    decisions = (
        await db.scalars(
            select(OrchestrationDecision)
            .where(
                OrchestrationDecision.org_id == org_id,
                OrchestrationDecision.flow_id == flow_id,
                OrchestrationDecision.node_id == node_id,
                OrchestrationDecision.kind == CONTINUATION_KIND,
                OrchestrationDecision.actor_kind == "service",
                OrchestrationDecision.actor_id == "system:operations-continuation",
                OrchestrationDecision.from_state == "failed",
                OrchestrationDecision.to_state == "running",
            )
            .order_by(OrchestrationDecision.created_at.desc())
            .limit(101)
        )
    ).all()
    if len(decisions) > 100:
        raise HTTPException(409, "Fixture continuation history exceeds bounded readback.")
    matching = []
    for decision in decisions:
        try:
            detail = json.loads(decision.reason)
        except (TypeError, ValueError):
            continue
        if (
            not isinstance(detail, dict)
            or detail.get("execution_id") != execution.id
            or detail.get("attempt") != execution.cycle
            or detail.get("source_run_id") != report.run_id
            or detail.get("source_report_digest") != report_digest(report)
            or type(detail.get("claim_generation")) is not int
            or type(detail.get("prior_claim_generation")) is not int
            or detail["claim_generation"] != detail["prior_claim_generation"] + 1
            or not isinstance(detail.get("failure_decision_id"), str)
        ):
            continue
        failed = await db.get(OrchestrationDecision, detail["failure_decision_id"])
        if (
            failed is None
            or failed.org_id != org_id
            or failed.flow_id != flow_id
            or failed.node_id != node_id
            or failed.kind != "result_observed"
            or failed.actor_kind != "service"
            or failed.actor_id != "system:orchestration-results"
            or failed.to_state != "failed"
            or failed.created_at > decision.created_at
        ):
            continue
        try:
            reason = json.loads(failed.reason)
        except (TypeError, ValueError):
            continue
        if (
            not isinstance(reason, dict)
            or reason.get("failed_execution_id") != execution.id
            or reason.get("attempt") != execution.cycle
            or reason.get("run_id") != report.run_id
            or reason.get("status_source") != "claim_released"
        ):
            continue
        matching.append(
            {
                "continuation_decision_sha256": hashlib.sha256(decision.id.encode()).hexdigest(),
                "failure_decision_sha256": hashlib.sha256(failed.id.encode()).hexdigest(),
                "worker_report_sha256": detail["source_report_digest"],
                "claim_generation_advanced": True,
            }
        )
    return matching[0] if len(matching) == 1 else None


async def _successor(db, *, org_id, flow_id, node_id, cycle, successor_node_id):
    if successor_node_id is None:
        return None
    if successor_node_id == node_id:
        raise HTTPException(409, "Fixture successor cannot be its own node.")
    edge = await db.scalar(
        select(OrchestrationEdge).where(
            OrchestrationEdge.org_id == org_id,
            OrchestrationEdge.flow_id == flow_id,
            OrchestrationEdge.from_node_id == node_id,
            OrchestrationEdge.to_node_id == successor_node_id,
        )
    )
    successor = await db.scalar(
        select(OrchestrationNode).where(
            OrchestrationNode.org_id == org_id, OrchestrationNode.flow_id == flow_id, OrchestrationNode.id == successor_node_id
        )
    )
    if edge is None or successor is None:
        return None
    outcomes = (
        await db.scalars(
            select(OrchestrationDecision)
            .where(
                OrchestrationDecision.org_id == org_id,
                OrchestrationDecision.flow_id == flow_id,
                OrchestrationDecision.node_id == node_id,
                OrchestrationDecision.kind == "result_observed",
                OrchestrationDecision.actor_kind == "service",
                OrchestrationDecision.to_state == "passed",
            )
            .order_by(OrchestrationDecision.created_at.desc())
            .limit(100)
        )
    ).all()
    verified = None
    for outcome in outcomes:
        try:
            reason = json.loads(outcome.reason)
        except (TypeError, ValueError):
            continue
        if isinstance(reason, dict) and reason.get("attempt") == cycle:
            verified = outcome
            break
    if verified is None:
        return None
    dispatch = await db.scalar(
        select(OrchestrationDecision)
        .where(
            OrchestrationDecision.org_id == org_id,
            OrchestrationDecision.flow_id == flow_id,
            OrchestrationDecision.node_id == successor_node_id,
            OrchestrationDecision.kind == "node_dispatched",
            OrchestrationDecision.actor_kind == "service",
            OrchestrationDecision.from_state == "ready",
            OrchestrationDecision.to_state == "running",
            OrchestrationDecision.created_at >= verified.created_at,
        )
        .order_by(OrchestrationDecision.created_at.desc())
        .limit(1)
    )
    if dispatch is None:
        return None
    return {"node_id": successor.id, "dispatch_decision_id": dispatch.id, "observed_after_result": True}


def _control_renewal(report, read):
    execution = read(f"TENANT#{report.org_id}", f"EXEC#{report.run_id}") or {}
    try:
        worker_attempt = int(execution["current_attempt"]["N"])
        if worker_attempt < 1:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    ledger = read(f"TENANT#{report.org_id}", f"REG#{report.run_id}#{worker_attempt}") or {}
    try:
        epoch = int(ledger["credential_epoch"]["N"])
        generation = int(ledger["generation"]["N"])
        rotation = ledger["rotation_id"]["S"]
        if (
            execution["tenant_id"] != {"S": report.org_id}
            or execution["invocation_id"] != {"S": report.run_id}
            or execution["current_attempt"] != {"N": str(worker_attempt)}
            or execution["flow_id"] != {"S": report.flow_id}
            or execution["orchestration_node_id"] != {"S": report.node_id}
            or execution["orchestration_node_attempt"] != {"N": str(report.attempt)}
            or execution["current_credential_epoch"] != {"N": str(epoch)}
            or not execution["workload_binding"]["S"]
            or ledger["tenant_id"] != {"S": report.org_id}
            or ledger["invocation_id"] != {"S": report.run_id}
            or ledger["attempt"] != {"N": str(worker_attempt)}
            or ledger["workload_binding"] != execution["workload_binding"]
            or not 1 < epoch <= 1000000
            or generation < 1
            or not isinstance(rotation, str)
            or not re.fullmatch(r"[0-9a-f-]{36}", rotation)
        ):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "worker_report_sha256": report_digest(report),
        "credential_epoch": epoch,
        "rotation_sha256": hashlib.sha256(rotation.encode()).hexdigest(),
    }


def _worker_exit(report, operation_id, read):
    partition = f"TENANT#{report.org_id}"
    execution = read(partition, f"EXEC#{report.run_id}") or {}
    rows = [read(partition, f"CAMPAIGN_{kind}#{operation_id}") or {} for kind in ("ENROLL", "EXIT", "RETIRE")]
    try:
        enroll, exit_record, retire = (TypeDeserializer().deserialize(row["receipt"]) for row in rows)
        binding = exit_record["binding"]
        worker = binding["execution"]
        version = exit_record["expected_version"]
        retired_at = datetime.fromisoformat(retire["recorded_at"])
        if not (
            execution["invocation_id"] == {"S": report.run_id}
            and execution["tenant_id"] == {"S": report.org_id}
            and execution["campaign_retirement_operation"] == {"S": operation_id}
            and execution["status"]["S"] in ("revoked", "completed", "cancelled")
            and worker["invocation_id"] == {"S": report.run_id}
            and worker["tenant_id"] == {"S": report.org_id}
            and worker["flow_id"] == {"S": report.flow_id}
            and worker["orchestration_node_id"] == {"S": report.node_id}
            and worker["orchestration_node_attempt"] == {"N": str(report.attempt)}
            and worker["current_attempt"] == execution["current_attempt"]
            and isinstance(worker["source_revision"]["S"], str)
            and isinstance(worker["definition_revision"]["S"], str)
            and re.fullmatch(r"[0-9a-f]{40}", worker["source_revision"]["S"])
            and re.fullmatch(r"[0-9a-f]{40}", worker["definition_revision"]["S"])
            and retired_at.tzinfo is not None
            and retired_at.utcoffset() is not None
            and worker["workload_binding"] == execution["workload_binding"]
            and worker["status"] == {"S": "active"}
            and exit_record["status"] == "workload_exited"
            and exit_record["tenant"] == report.org_id
            and exit_record["invocation"] == report.run_id
            and exit_record["operation_id"] == operation_id
            and enroll["operation_id"] == operation_id
            and enroll["binding"] == binding
            and enroll["version"] == version
            and retire["binding"] == binding
            and retire["request"]["expected_version"] == version
            and retire["request"]["operation_id"] == operation_id
            and retire["request"]["tenant"] == report.org_id
            and retire["request"]["invocation"] == report.run_id
            and enroll["request"]["human"] == exit_record["human"] == retire["request"]["human"]
            and retire["status"] == "authority_revoked"
        ):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "worker_report_sha256": report_digest(report),
        "operation_sha256": hashlib.sha256(operation_id.encode()).hexdigest(),
        "source_revision": worker["source_revision"]["S"],
        "definition_revision": worker["definition_revision"]["S"],
        "retired_at": retired_at.isoformat(),
        "exit_sha256": hashlib.sha256(json.dumps(exit_record, sort_keys=True).encode()).hexdigest(),
    }


async def read_fixture_evidence(
    db, *, org_id, flow_id, node_id, cycle, successor_node_id=None, control_renewal=False, worker_operation_id=None, read_authority=None
):
    node = await db.scalar(
        select(OrchestrationNode).where(OrchestrationNode.org_id == org_id, OrchestrationNode.flow_id == flow_id, OrchestrationNode.id == node_id)
    )
    if node is None:
        raise HTTPException(404, "No such fixture node in this tenant and flow.")
    execution = await db.scalar(
        select(OrchestrationExecution).where(
            OrchestrationExecution.org_id == org_id,
            OrchestrationExecution.flow_id == flow_id,
            OrchestrationExecution.node_id == node_id,
            OrchestrationExecution.cycle == cycle,
        )
    )
    if execution is None:
        raise HTTPException(404, "No such fixture cycle in this tenant and flow.")
    actions = (
        await db.scalars(
            select(OrchestrationAction)
            .where(OrchestrationAction.org_id == org_id, OrchestrationAction.execution_id == execution.id, OrchestrationAction.kind.in_(FIELDS))
            .order_by(OrchestrationAction.created_at, OrchestrationAction.id)
            .limit(101)
        )
    ).all()
    if len(actions) > 100 or any(action.status not in ActionStatus._value2member_map_ for action in actions):
        raise HTTPException(409, "Fixture action inventory exceeds the bounded readback.")
    continuation = await _continuation(db, org_id=org_id, flow_id=flow_id, node_id=node_id, execution=execution)
    renewal = None
    worker_exit = None
    if control_renewal and continuation is not None:
        if read_authority is None:
            raise HTTPException(503, "Fixture credential renewal readback is unavailable.")
        report = await db.get(OrchestrationRunReport, attempt_run_id(node_id, execution.cycle))
        try:
            renewal = await run_in_threadpool(_control_renewal, report, read_authority)
        except (AuthorityStoreError, OSError):
            raise HTTPException(503, "Fixture credential renewal readback is unavailable.") from None
    if worker_operation_id is not None and continuation is not None:
        if read_authority is None:
            raise HTTPException(503, "Fixture worker exit readback is unavailable.")
        report = await db.get(OrchestrationRunReport, attempt_run_id(node_id, execution.cycle))
        try:
            worker_exit = await run_in_threadpool(_worker_exit, report, worker_operation_id, read_authority)
        except (AuthorityStoreError, OSError):
            raise HTTPException(503, "Fixture worker exit readback is unavailable.") from None
    return {
        "contract": "operations-fixture-evidence-v1",
        "flow_id": flow_id,
        "node_id": node_id,
        "cycle": cycle,
        "node_state": node.state,
        "execution_status": execution.status,
        "actions": [_project(action) for action in actions],
        "continuation": continuation,
        "credential_renewal": renewal,
        "worker_exit": worker_exit,
        "successor": await _successor(db, org_id=org_id, flow_id=flow_id, node_id=node_id, cycle=cycle, successor_node_id=successor_node_id),
    }
