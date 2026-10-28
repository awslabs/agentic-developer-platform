"""Freeze scheduled assessment targets at their configured UTC tick."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.binding import Binding
from l5_services.models.event import EventReceipt, semantic_key
from l5_services.run_input import validate_run_input


def previous_closed_month_query(template, tick):
    report_end = tick.date().replace(day=1)
    report_start = (report_end - timedelta(days=1)).replace(day=1)
    return {**deepcopy(template), "start": report_start.isoformat(), "end": report_end.isoformat()}


async def receive_schedule_tick(session, *, tenant_id, product_id, project_id, trigger_id,
                                scheduled_at, now=None, service_id="security"):
    if (not all(isinstance(value, str) and 0 < len(value) <= 255 for value in (
            tenant_id, product_id, project_id, trigger_id))
            or service_id not in {"security", "finops"}
            or not isinstance(scheduled_at, datetime) or scheduled_at.tzinfo is None
            or scheduled_at.utcoffset() is None):
        raise HTTPException(422, detail={"code": "validation_error"})
    tick = scheduled_at.astimezone(UTC)
    instant = tick.isoformat().replace("+00:00", "Z")
    event_id = f"schedule:{instant}"
    key = (tenant_id, product_id, project_id, service_id, trigger_id, event_id)
    original = await session.get(EventReceipt, key)
    if original is not None:
        return original

    configuration = await session.scalar(select(Configuration).where(
        Configuration.tenant_id == tenant_id, Configuration.product_id == product_id,
        Configuration.project_id == project_id, Configuration.service_id == service_id,
    ))
    if configuration is None:
        raise HTTPException(404, detail={"code": "not_found"})
    version = await session.get(ConfigurationVersion, (
        tenant_id, configuration.configuration_id, configuration.current_revision,
    ))
    matches = [item for item in version.settings.get("triggers", []) if item.get("trigger_id") == trigger_id]
    trigger = matches[0] if len(matches) == 1 else None
    reason = None
    target = None
    run_input = None
    if (version.state != "ready" or version.settings.get("enabled") is not True
            or trigger is None or trigger.get("enabled") is not True):
        reason = "trigger_disabled"
    elif trigger.get("kind") != "schedule":
        reason = "trigger_mismatch"
    elif service_id == "finops":
        template = trigger.get("query_template")
        received_at = now or datetime.now(UTC)
        if (not isinstance(received_at, datetime) or received_at.tzinfo is None
                or received_at.utcoffset() is None):
            raise HTTPException(422, detail={"code": "validation_error"})
        if (tick.day, tick.hour, tick.minute, tick.second, tick.microsecond) != (1, 0, 0, 0, 0):
            reason = "schedule_mismatch"
        elif received_at.astimezone(UTC) > tick + timedelta(days=1):
            reason = "missed_tick"
        elif (trigger.get("schedule") != "0 0 1 * *"
              or trigger.get("period_template") != "previous_closed_month"
              or type(trigger.get("template_revision")) is not int or trigger["template_revision"] < 1
              or not isinstance(template, dict) or set(template) != {
                  "metric", "granularity", "group_by", "currency"}
              or not isinstance(trigger.get("question"), str)
              or not isinstance(trigger.get("binding_id"), str)
              or not trigger["binding_id"]):
            reason = "template_invalid"
        else:
            binding = await session.get(Binding, (tenant_id, trigger["binding_id"]))
            if (binding is None or binding.service_id != service_id or binding.state != "ready"
                    or binding.configuration_id != configuration.configuration_id
                    or (binding.product_id, binding.project_id) != (product_id, project_id)
                    or ("binding_generation" in trigger
                        and trigger["binding_generation"] != binding.generation)):
                reason = "binding_unavailable"
            else:
                query = previous_closed_month_query(template, tick)
                run_input = {"service_id": "finops", "capability": "cost_inquiry",
                             "configuration_revision": version.revision,
                             "binding_id": trigger["binding_id"], "question": trigger["question"],
                             "query": query, "sources": deepcopy(trigger.get("source_refs") or [])}
                try:
                    validate_run_input(run_input, today=tick.date())
                except HTTPException:
                    run_input = None
                    reason = "template_invalid"
                else:
                    target = {**deepcopy(trigger), "binding_generation": binding.generation,
                              "configuration_revision": version.revision, "scheduled_at": instant,
                              "query": deepcopy(query)}
    else:
        sources = trigger.get("source_refs") or []
        if (trigger.get("binding_id") is None or trigger.get("capability") is None
                or ("source_refs" in version.settings and any(
                    source not in version.settings["source_refs"] for source in sources
                ))):
            reason = "source_scope_conflict"
        else:
            run_input = {"configuration_revision": version.revision, "binding_id": trigger["binding_id"],
                         "capability": trigger["capability"], "sources": deepcopy(sources)}
            validate_run_input(run_input)
            target = deepcopy(trigger)

    receipt = EventReceipt(
        tenant_id=tenant_id, product_id=product_id, project_id=project_id, service_id=service_id,
        trigger_id=trigger_id, event_id=event_id, event_kind="schedule", source_ref=None,
        configuration_id=configuration.configuration_id, configuration_revision=version.revision,
        target=target, run_input=run_input, state="rejected" if reason else "pending", reason=reason,
        received_at=now or datetime.now(UTC), retry_at=tick,
    )
    receipt.idempotency_key = semantic_key(receipt)
    session.add(receipt)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        original = await session.get(EventReceipt, key)
        if original is None:
            raise
        return original
    return receipt
