"""Freeze scheduled assessment targets at their configured UTC tick."""

from copy import deepcopy
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.event import EventReceipt, semantic_key
from l5_services.run_input import validate_run_input


async def receive_schedule_tick(session, *, tenant_id, product_id, project_id, trigger_id,
                                scheduled_at, now=None):
    if (not all(isinstance(value, str) and 0 < len(value) <= 255 for value in (
            tenant_id, product_id, project_id, trigger_id))
            or not isinstance(scheduled_at, datetime) or scheduled_at.tzinfo is None
            or scheduled_at.utcoffset() is None):
        raise HTTPException(422, detail={"code": "validation_error"})
    instant = scheduled_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    event_id = f"schedule:{instant}"
    key = (tenant_id, product_id, project_id, "security", trigger_id, event_id)
    original = await session.get(EventReceipt, key)
    if original is not None:
        return original

    configuration = await session.scalar(select(Configuration).where(
        Configuration.tenant_id == tenant_id, Configuration.product_id == product_id,
        Configuration.project_id == project_id, Configuration.service_id == "security",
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
        tenant_id=tenant_id, product_id=product_id, project_id=project_id, service_id="security",
        trigger_id=trigger_id, event_id=event_id, event_kind="schedule", source_ref=None,
        configuration_id=configuration.configuration_id, configuration_revision=version.revision,
        target=target, run_input=run_input, state="rejected" if reason else "pending", reason=reason,
        received_at=now or datetime.now(UTC), retry_at=scheduled_at.astimezone(UTC),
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
