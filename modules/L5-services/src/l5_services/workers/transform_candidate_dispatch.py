"""Direct invocation of one admitted candidate while ordinary consumers are paused.

AWS IAM authenticates the Lambda invocation. The envelope selects existing work;
it grants no Product or provider authority. The installed candidate callback must
independently obtain current fenced broker/source authority before native work.
"""

from sqlalchemy import select

from l5_services.adapters.transform.qualification_candidate import (
    ACTION,
    CandidateSelection,
    digest,
)
from l5_services.api.bindings import _intent_hash
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork

from l5_services.transform_candidate_protocol import (
    PROTOCOL,
    REQUEST_KEY,
    CandidateDispatch,
    original_deadline,
    request_from_observation as request_from_observation,
    validate_response as validate_response,
)


def _matches(intent, selected):
    return (
        intent is not None
        and intent.service_id == "transform"
        and all(
            getattr(intent, field) == getattr(selected, field)
            for field in ("tenant_id", "product_id", "project_id", "operation_id")
        )
        and intent.intent_hash == _intent_hash(intent)
        and intent.request.get("action") == ACTION
        and intent.request.get("purpose") == ACTION
        and intent.request.get("qualified") is False
        and digest(intent.request) == selected.request_sha256
    )


def _time_budget(request, now, remaining_millis):
    CandidateSelection.model_validate(request["selection"])
    deadline = original_deadline(request, now)
    if (
        type(remaining_millis) is not int
        or remaining_millis < ((deadline - now).total_seconds() + 30) * 1000
    ):
        raise ValueError(
            "Original candidate deadline or invocation settlement budget is unavailable"
        )


def _receipt(selected, operation, work):
    return {
        "protocol": PROTOCOL,
        "operation_id": selected.operation_id,
        "request_sha256": selected.request_sha256,
        "state": operation.state,
        "work_state": "completed"
        if work.completed_at is not None
        else "blocked"
        if work.blocked_at is not None
        else "pending",
        "terminal_observed": (operation.readback_ref or {}).get("terminal_observed")
        is True,
        "qualified": False,
        "normal_run_admitted": False,
    }


async def dispatch_candidate(event, service, context):
    from l5_services.workers.bindings import execute_setup_work

    if (
        not isinstance(event, dict)
        or set(event) != {REQUEST_KEY}
        or service.service_id != "transform"
        or not callable(service.transform_qualification_execute)
    ):
        raise ValueError(
            "Candidate dispatch requires the installed Transform callback and exact protocol"
        )
    selected = CandidateDispatch.from_value(event[REQUEST_KEY])
    now = service.clock()
    async with service.sessions() as session:
        intent = await session.get(
            SetupIntent, (selected.tenant_id, selected.operation_id)
        )
        operation = await session.get(
            BindingOperation, (selected.tenant_id, selected.operation_id)
        )
        work = (
            await session.scalars(
                select(SetupWork)
                .where(
                    SetupWork.tenant_id == selected.tenant_id,
                    SetupWork.operation_id == selected.operation_id,
                )
                .limit(2)
            )
        ).all()
        if (
            not _matches(intent, selected)
            or operation is None
            or operation.action != ACTION
            or len(work) != 1
            or work[0].generation != 1
            or work[0].dispatch_attempt_limit != 1
        ):
            raise ValueError(
                "Candidate dispatch does not match one original admitted setup"
            )
        work = work[0]
        # A replay can report a retained outcome without claiming work or renewing
        # any deadline. The owner API remains the source of detailed observations.
        if work.completed_at is not None or work.blocked_at is not None:
            return _receipt(selected, operation, work)
        if operation.state not in {"accepted", "running", "outcome_unknown"}:
            raise ValueError("Original candidate is unavailable")
        _time_budget(intent.request, now, context.get_remaining_time_in_millis())
        envelope = {
            "schema_version": "1.0",
            "work_id": work.work_id,
            "generation": work.generation,
        }

    async def execute(intent, claim):
        # Recheck the selected immutable identity after acquiring the same fenced
        # SetupWork lease used by queue delivery. Only the installed callback may
        # obtain broker credentials, capture source or launch the original Pod.
        if not _matches(intent, selected):
            raise ValueError("Candidate changed before its fenced execution")
        _time_budget(
            intent.request, service.clock(), context.get_remaining_time_in_millis()
        )
        await service.transform_qualification_execute(intent, claim)

    await execute_setup_work(
        service.sessions,
        envelope,
        service.binding_authorize,
        now=now,
        clock=service.clock,
        transform_qualification_execute=execute,
    )
    async with service.sessions() as session:
        operation = await session.get(
            BindingOperation, (selected.tenant_id, selected.operation_id)
        )
        work = await session.get(SetupWork, (selected.tenant_id, envelope["work_id"]))
        return _receipt(selected, operation, work)
