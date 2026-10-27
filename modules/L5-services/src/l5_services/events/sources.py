"""Admit a durable source receipt only through current Product work authority."""

from copy import deepcopy
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from l5_services.admission import submit_and_dispatch
from l5_services.models.configuration import Configuration
from l5_services.models.event import EventReceipt, semantic_key
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run


async def admit_source_receipt(session, sessions, receipt, verify_target, publish, *, now=None,
                               budget_guard=None):
    receipt = await session.get(EventReceipt, (
        receipt.tenant_id, receipt.product_id, receipt.project_id, receipt.service_id,
        receipt.trigger_id, receipt.event_id,
    ), with_for_update=True)
    if receipt is None:
        raise HTTPException(404, detail={"code": "not_found"})
    if receipt.state == "rejected":
        raise HTTPException(409, detail={"code": receipt.reason})
    if receipt.state not in {"pending", "admitted"} or receipt.run_input is None:
        raise HTTPException(409, detail={"code": "event_unavailable"})
    if receipt.event_kind == "schedule":
        scheduled_at = datetime.fromisoformat(receipt.event_id.removeprefix("schedule:").replace("Z", "+00:00"))
        if (now or datetime.now(UTC)) < scheduled_at:
            raise HTTPException(409, detail={"code": "schedule_not_due"})

    key = semantic_key(receipt)
    stored = await session.scalar(select(RunReceipt).where(
        RunReceipt.tenant_id == receipt.tenant_id, RunReceipt.product_id == receipt.product_id,
        RunReceipt.project_id == receipt.project_id, RunReceipt.service_id == receipt.service_id,
        RunReceipt.operation == "submit", RunReceipt.idempotency_key == key,
    ))
    if stored is not None:
        run = await session.get(Run, (receipt.tenant_id, stored.run_id))
        if run is None or run.input != receipt.run_input or run.admission.get("event_id") != receipt.event_id:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        if receipt.run_id != run.run_id or receipt.state != "admitted":
            receipt.run_id, receipt.state, receipt.reason = run.run_id, "admitted", None
            await session.commit()
        return run

    configuration = await session.get(Configuration, (receipt.tenant_id, receipt.configuration_id))
    if configuration is None or configuration.current_revision != receipt.configuration_revision:
        raise HTTPException(409, detail={"code": "stale_revision"})
    verified, source_client = await verify_target(receipt)
    scope = verified.get("scope") or {}
    trigger = verified.get("trigger") or {}
    selected = receipt.target or {}
    if (tuple(scope.get(field) for field in ("tenant_id", "product_id", "project_id"))
            != (receipt.tenant_id, receipt.product_id, receipt.project_id)
            or verified.get("service_id") != receipt.service_id or verified.get("actor_type") != "service"
            or verified.get("configuration_id") != receipt.configuration_id
            or verified.get("configuration_revision") != receipt.configuration_revision
            or verified.get("event_id") != receipt.event_id
            or any(trigger.get(field) != selected.get(field) for field in (
                "trigger_id", "kind", "enabled", "capability", "binding_id",
                *(("source_refs",) if receipt.service_id == "security" else ("resource_refs", "telemetry_refs")),
            ))):
        raise HTTPException(404, detail={"code": "not_found"})
    verified = deepcopy(verified)
    if receipt.service_id == "security":
        if (receipt.event_kind == "pull_request" and
                receipt.source_ref not in receipt.run_input["sources"]):
            raise HTTPException(404, detail={"code": "not_found"})
        verified["trigger"]["source_refs"] = receipt.run_input["sources"]
        verified["event_kind"] = receipt.event_kind
        verified["event_source_ref"] = deepcopy(receipt.source_ref)
    budget_kwargs = {"budget_guard": budget_guard} if receipt.service_id == "devops" else {}
    run = await submit_and_dispatch(session, sessions, source_client, publish, receipt.run_input,
                                    verified, key, now=now, **budget_kwargs)
    receipt.run_id, receipt.state, receipt.reason = run.run_id, "admitted", None
    await session.commit()
    return run
