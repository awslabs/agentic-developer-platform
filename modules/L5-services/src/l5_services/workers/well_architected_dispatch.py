"""Inspect or execute one original Product work item while consumers are paused.

IAM authenticates the operator invocation. Selection supplies no provider or
Product authority: all effects use the installed ExecutionService's normal
broker, source, budget, attempt, lease and fence checks.
"""

import hashlib
import json
from datetime import UTC

from sqlalchemy import select

from l5_services.api.bindings import _intent_hash
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.models.work import Work
from l5_services.well_architected_dispatch_protocol import PROTOCOL, REQUEST_KEY, validate_request


def _utc(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


async def _parent(session, selection):
    setup = selection["parent_kind"] == "setup"
    parent = await session.get(SetupIntent if setup else Run, (selection["tenant_id"], selection["parent_id"]))
    scope = {field: selection[field] for field in ("tenant_id", "product_id", "project_id")}
    if (parent is None or parent.service_id != "well_architected"
            or any(getattr(parent, field) != value for field, value in scope.items())):
        raise ValueError("Selected original parent does not belong to this Product and service")
    if setup:
        operation = await session.get(BindingOperation, (parent.tenant_id, parent.operation_id))
        if (parent.intent_hash != _intent_hash(parent)
                or any(parent.scope.get(field) != value for field, value in scope.items())
                or operation is None or operation.action != parent.request.get("action")):
            raise ValueError("Original immutable setup intent does not match")
        return parent, operation.state, parent.intent_hash
    if (parent.origin != "adp_submitted" or not isinstance(parent.admission, dict)
            or not isinstance(parent.admission.get("scope"), dict)
            or any(parent.admission["scope"].get(field) != value for field, value in scope.items())):
        raise ValueError("Selected run lacks original Product admission")
    pinned = {field: getattr(parent, field) for field in (
        "tenant_id", "product_id", "project_id", "service_id", "run_id", "origin",
        "configuration_id", "configuration_revision", "binding_id", "binding_generation",
        "trigger_id", "input", "admission",
    )}
    pinned["deadline_at"] = _utc(parent.deadline_at).isoformat()
    digest = hashlib.sha256(json.dumps(pinned, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return parent, parent.state, digest


def _work_view(work):
    if work is None:
        return None
    return {
        "work_id": work.work_id, "generation": work.generation, "fence": work.fence,
        "due_at": _utc(work.due_at).isoformat(),
        "state": "completed" if work.completed_at is not None else "blocked" if work.blocked_at is not None else "pending",
        "lease_until": _utc(work.lease_until).isoformat() if work.lease_until is not None else None,
    }


def _unavailable(work, now):
    if work is None:
        return "no_current_work"
    if work.completed_at is not None:
        return "completed"
    if work.blocked_at is not None:
        return "blocked"
    if _utc(work.due_at) > now:
        return "not_due"
    if work.lease_until is not None and _utc(work.lease_until) > now:
        return "leased"
    return None


async def dispatch_selected_work(event, service, context):
    request = validate_request(event)
    if service.service_id != "well_architected":
        raise ValueError("Dispatch requires the installed Well-Architected worker")
    selection = request["selection"]
    model = SetupWork if selection["parent_kind"] == "setup" else Work
    parent_column = model.operation_id if model is SetupWork else model.run_id
    now = _utc(service.clock())
    async with service.sessions() as session:
        _, state, digest = await _parent(session, selection)
        if request["action"] == "dispatch" and digest != request["parent_sha256"]:
            raise ValueError("The original parent changed after inspection")
        query = select(model).where(model.tenant_id == selection["tenant_id"], parent_column == selection["parent_id"])
        if request["action"] == "inspect":
            due = (await session.scalars(query.where(model.completed_at.is_(None), model.blocked_at.is_(None),
                                                    model.due_at <= now).limit(2))).all()
            if len(due) > 1:
                raise ValueError("More than one current due work item requires reconciliation")
            work = due[0] if due else await session.scalar(query.where(
                model.completed_at.is_(None), model.blocked_at.is_(None)).order_by(model.due_at).limit(1))
        else:
            work = await session.scalar(query.where(model.work_id == request["work"]["work_id"]))
            if work is None or work.generation != request["work"]["generation"]:
                raise ValueError("Selected work does not belong to the original parent and generation")
        reason = _unavailable(work, now)
        if work is not None:
            # Normal opaque envelopes omit tenant and work type. Fail closed on
            # cross-tenant or cross-table collisions before that normal route.
            matches = []
            for candidate_model in (Work, SetupWork):
                matches.extend((await session.scalars(select(candidate_model.tenant_id).where(
                    candidate_model.work_id == work.work_id).limit(2))).all())
            if matches != [selection["tenant_id"]]:
                raise ValueError("Opaque work ID is ambiguous")
        if request["action"] == "dispatch" and work.fence != request["work"]["fence"]:
            reason = "stale_inspection"
        receipt = {
            "protocol": PROTOCOL, "action": request["action"], "selection": selection,
            "parent_sha256": digest, "parent_state": state, "work": _work_view(work),
            "outcome": "noop" if reason else "ready", "reason": reason,
            "worker_returned": None, "native_acceptance": "not_evaluated",
            "release_qualification": "not_evaluated",
        }
        if request["action"] == "inspect" or reason:
            return receipt
        envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
    # At most one existing transition. The worker rechecks due_at and claims its
    # normal fence; a losing claim is explicitly incomplete. Unknown native Start
    # outcomes retain their original WorkerAttempt and use normal reconciliation.
    executed = await service.execute(envelope)
    if type(executed) is not bool:
        raise RuntimeError("ExecutionService did not return an explicit work outcome")
    async with service.sessions() as session:
        _, state, current_digest = await _parent(session, selection)
        if current_digest != digest:
            raise ValueError("Original parent changed during dispatch; inspect retained work")
        work = await session.get(model, (selection["tenant_id"], envelope["work_id"]))
        if work is None:
            raise ValueError("Original work history is unavailable")
        return {**receipt, "parent_state": state, "work": _work_view(work),
                "outcome": "worker_completed" if executed else "worker_incomplete",
                "reason": None if executed else "worker_did_not_complete", "worker_returned": executed}
