"""Import provider-observed work only after matching an explicit scoped binding."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.devops_observation import NativeRunIdentity
from l5_services.models.run import Run


async def import_native_task(session, binding: Binding, scope: dict, task: dict, *, now: datetime,
                             source="provider_readback"):
    configuration = await session.get(Configuration, (scope["tenant_id"], binding.configuration_id))
    if (binding.tenant_id != scope["tenant_id"] or binding.product_id != scope["product_id"]
            or binding.project_id != scope["project_id"] or binding.service_id != "devops"
            or binding.scope != scope or binding.state != "ready" or configuration is None
            or configuration.service_id != "devops" or configuration.product_id != scope["product_id"]
            or configuration.project_id != scope["project_id"]
            or configuration.current_revision != binding.revision
            or configuration.relationship_revision != scope.get("relationship_revision")
            or (binding.native_resource_ref or {}).get("record_type") != "agent_space"):
        raise HTTPException(404, detail={"code": "not_found"})
    space_id = binding.native_resource_ref["record_id"]
    connection_id = binding.connection_ref.get("source_connection_id")
    execution_id = task.get("executionId")
    if (task.get("agentSpaceId") != space_id or task.get("taskType") not in {"INVESTIGATION", "MITIGATION"}
            or source not in {"provider_readback", "native_event"}
            or not isinstance(connection_id, str) or not connection_id
            or not isinstance(execution_id, str) or not 1 <= len(execution_id) <= 128):
        raise HTTPException(404, detail={"code": "not_found"})
    key = (scope["tenant_id"], connection_id, space_id, execution_id)
    existing = await session.get(NativeRunIdentity, key)
    if existing is not None:
        return await session.get(Run, (scope["tenant_id"], existing.run_id))
    submitted = (await session.scalars(select(Run).where(
        Run.tenant_id == scope["tenant_id"], Run.product_id == scope["product_id"],
        Run.project_id == scope["project_id"], Run.binding_id == binding.binding_id,
        Run.service_id == "devops", Run.origin == "adp_submitted",
        Run.native_job_ref["record_id"].as_string() == execution_id,
    ))).all()
    if len(submitted) > 1:
        raise ValueError("provider identity resolves to multiple admitted runs")
    if submitted and (submitted[0].native_job_ref.get("source_connection_id") == connection_id
                      and (submitted[0].admission or {}).get("native_space_ref") == binding.native_resource_ref):
        return submitted[0]
    run = Run(
        tenant_id=scope["tenant_id"], run_id=str(uuid4()), product_id=scope["product_id"],
        project_id=scope["project_id"], service_id="devops", configuration_id=binding.configuration_id,
        configuration_revision=binding.revision, binding_id=binding.binding_id,
        binding_generation=binding.generation, trigger_id="native", origin="native", scope=scope,
        input={"service_id": "devops", "capability": task["taskType"].lower(),
               "source": source, "native_task_id": task.get("taskId")}, admission=None,
        state="running", provider_state="unknown", deadline_at=now + timedelta(days=1),
        next_check_at=now + timedelta(minutes=1),
        native_job_ref={"tenant_id": scope["tenant_id"], "project_id": scope["project_id"],
                        "source_connection_id": connection_id, "record_type": "native_job",
                        "record_id": execution_id, "record_revision": execution_id},
        monitoring={"state": "current" if source == "provider_readback" else "not_started",
                    "progress_state": "unknown", "poll_attempts": 0,
                    "consecutive_poll_errors": 0, "next_poll_at": (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                    **({"last_successful_poll_at": now.isoformat().replace("+00:00", "Z")}
                       if source == "provider_readback" else {}), "attribution": task.get("createdBy"),
                    "native_status": task.get("status", "unknown")},
    )
    session.add(run)
    session.add(NativeRunIdentity(tenant_id=scope["tenant_id"], connection_id=connection_id,
                                  space_id=space_id, execution_id=execution_id, run_id=run.run_id))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await session.get(NativeRunIdentity, key)
        if existing is None:
            raise
        return await session.get(Run, (scope["tenant_id"], existing.run_id))
    return run


async def readback_native_tasks(session, binding: Binding, scope: dict, provider_session, *, now: datetime):
    """Bounded provider listing for an explicitly selected, verified space."""
    identity = binding.provider_identity or {}
    if not identity or any(getattr(provider_session, field, None) != identity.get(field)
                           for field in ("account_id", "region", "role_arn")):
        raise HTTPException(404, detail={"code": "not_found"})
    space_id = (binding.native_resource_ref or {}).get("record_id")
    if not space_id or binding.scope != scope or binding.state != "ready":
        raise HTTPException(404, detail={"code": "not_found"})
    client = provider_session.client("devops-agent")
    observed = await asyncio.to_thread(client.get_agent_space, agentSpaceId=space_id)
    if (observed.get("agentSpace") or {}).get("agentSpaceId") != space_id:
        raise HTTPException(404, detail={"code": "not_found"})
    token = None
    seen = set()
    imports = []
    for _ in range(10):
        page = await asyncio.to_thread(client.list_backlog_tasks, agentSpaceId=space_id, limit=100,
                                       **({"nextToken": token} if token else {}))
        if not isinstance(page.get("tasks"), list) or len(page["tasks"]) > 100:
            raise ValueError("provider readback is not a bounded task page")
        for task in page["tasks"]:
            if task.get("agentSpaceId") != space_id:
                raise HTTPException(404, detail={"code": "not_found"})
            if task.get("taskType") in {"INVESTIGATION", "MITIGATION"} and task.get("executionId"):
                imports.append(await import_native_task(session, binding, scope, task, now=now))
        token = page.get("nextToken")
        if not token:
            return imports
        if token in seen:
            raise ValueError("provider readback repeated a page cursor")
        seen.add(token)
    raise ValueError("provider readback exceeded the page limit")
