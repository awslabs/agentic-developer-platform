"""IAM-only CloudWatch delivery into ordinary, owner-delegated L5 admission."""

import json
from datetime import UTC, datetime

from fastapi import HTTPException
from l5_services.devops.cloudwatch_alarms import cloudwatch_incident
from l5_services.devops.incident_events import receive_verified_incident
from l5_services.events.observations import observe
from l5_services.events.sources import admit_source_receipt
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy import select

from src.budget.devops_budget import require_devops_budget
from src.internal.l5_product_routes import service_actor
from src.l5_integration import incident_work_backend


async def admit_alarm(request, db, event):
    actor = service_actor(request)
    if actor.agent_registry_id != "l5-devops-alarms" or "l5:incident-admission" not in actor.credential_scopes:
        raise HTTPException(403, detail={"code": "access_denied"})
    if len(json.dumps(event).encode()) > 16384:
        raise HTTPException(413, detail={"code": "request_too_large"})
    candidates = (
        await db.execute(
            select(Configuration.tenant_id, Configuration.configuration_id)
            .join(
                ConfigurationVersion,
                (Configuration.tenant_id == ConfigurationVersion.tenant_id)
                & (Configuration.configuration_id == ConfigurationVersion.configuration_id)
                & (Configuration.current_revision == ConfigurationVersion.revision),
            )
            .where(Configuration.service_id == "devops", Configuration.handoff_state == "linked")
        )
    ).all()
    outcomes = []
    for tenant_id, configuration_id in candidates:
        configuration = await db.get(Configuration, (tenant_id, configuration_id), populate_existing=True)
        version = await db.get(ConfigurationVersion, (tenant_id, configuration_id, configuration.current_revision), populate_existing=True)
        for source in version.settings.get("devops", {}).get("incident_sources", []):
            if source.get("kind") != "cloudwatch_alarm" or event.get("resources") != [source.get("alarm_arn")]:
                continue
            source_id = source["source_id"]
            receipt_key = None
            try:
                incident = cloudwatch_incident(event, source)
                receipt = await receive_verified_incident(
                    db, configuration, version, source, incident, json.dumps(incident, sort_keys=True, separators=(",", ":")).encode()
                )
                receipt_key = (receipt.tenant_id, receipt.product_id, receipt.project_id, receipt.service_id, receipt.trigger_id, receipt.event_id)
                selected = incident_work_backend()(db, receipt)
                run = await admit_source_receipt(
                    db, selected.sessions, receipt, selected.incident_authority, selected.publish, budget_guard=require_devops_budget
                )
                observe(db, receipt, "admitted", datetime.now(UTC))
                await db.commit()
                outcomes.append({"source_id": source_id, "event_id": receipt.event_id, "state": "admitted", "run_id": run.run_id})
            except HTTPException as error:
                await db.rollback()
                # Transient errors use EventBridge/Lambda delivery retries. Durable
                # idempotency preserves already admitted Products on a partial retry.
                if error.status_code >= 500:
                    raise
                code = error.detail.get("code", "admission_denied") if isinstance(error.detail, dict) else "admission_denied"
                if receipt_key is not None:
                    from l5_services.models.event import EventReceipt

                    retained = await db.get(EventReceipt, receipt_key, populate_existing=True)
                    if retained is not None and retained.state != "admitted":
                        retained.state, retained.reason = "blocked", code
                        await db.commit()
                outcomes.append({"source_id": source_id, "state": "blocked", "reason": code})
    return {"deliveries": outcomes}
