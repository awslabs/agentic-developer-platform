"""Submit a pinned investigation through the provider's idempotent task boundary."""

import asyncio
import json
from hashlib import sha256

from l5_services.adapters.protocol import AdapterOutcome


def _selection(run, manifest, provider_session):
    admission = run.admission
    identity = admission["provider_identity"]
    space = admission["native_space_ref"]
    scope = admission["scope"]
    if (run.service_id != "devops" or run.input.get("capability") != "investigation"
            or (run.tenant_id, run.product_id, run.project_id) != (
                scope.get("tenant_id"), scope.get("product_id"), scope.get("project_id"))
            or (space.get("tenant_id"), space.get("project_id")) != (run.tenant_id, run.project_id)
            or space.get("source_connection_id") != admission["connection_ref"]["source_connection_id"]
            or space.get("record_type") != "agent_space" or not space.get("record_id")
            or manifest.get("scope") != scope or manifest.get("run_id") != run.run_id
            or manifest.get("configuration_revision") != run.configuration_revision
            or manifest.get("binding_generation") != run.binding_generation
            or manifest.get("resource_refs") != run.input["devops_input"]["resource_refs"]
            or manifest.get("telemetry_refs") != run.input["devops_input"]["telemetry_refs"]
            or provider_session.account_id != identity.get("account_id")
            or provider_session.region != identity.get("region")
            or provider_session.role_arn != identity.get("role_arn")):
        raise ValueError("investigation does not match pinned provider scope")
    return space["record_id"], provider_session.client("devops-agent")


def _description(run, manifest, attempt):
    manifest_hash = sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    expected_token = sha256(f"{run.tenant_id}:{run.run_id}:{manifest_hash}".encode()).hexdigest()
    if (attempt.run_id != run.run_id or attempt.input_hash != manifest_hash
            or attempt.idempotency_token != expected_token):
        raise ValueError("investigation attempt does not match pinned provider scope")
    description = json.dumps({
        "question": run.input["devops_input"]["question"],
        "scope": run.admission["scope"], "run_id": run.run_id,
        "event_id": run.admission.get("event_id"),
        "configuration_revision": run.configuration_revision,
        "binding_id": run.binding_id, "binding_generation": run.binding_generation,
        "resource_refs": manifest["resource_refs"],
        "telemetry_refs": manifest["telemetry_refs"],
        "attempt_id": attempt.attempt_id, "idempotency_token": attempt.idempotency_token,
    }, sort_keys=True, separators=(",", ":"))
    if len(description) > 10000:
        raise ValueError("investigation description exceeds provider limit")
    return description


def _outcome(run, space_id, task, description):
    if (task.get("agentSpaceId") != space_id or task.get("taskType") != "INVESTIGATION"
            or task.get("description") != description or not task.get("taskId")):
        return AdapterOutcome("unknown")
    execution_id = task.get("executionId")
    if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 128:
        return AdapterOutcome("unknown")
    native_ref = {"tenant_id": run.tenant_id, "project_id": run.project_id,
                  "source_connection_id": run.admission["connection_ref"]["source_connection_id"],
                  "record_type": "native_job", "record_id": execution_id, "record_revision": execution_id}
    return AdapterOutcome("accepted", native_job_ref=native_ref)


def _readback(client, run, space_id, description):
    token = None
    seen = set()
    matches = []
    while True:
        page = client.list_backlog_tasks(agentSpaceId=space_id, limit=100,
                                         **({"nextToken": token} if token else {}))
        tasks = page.get("tasks")
        if not isinstance(tasks, list):
            return AdapterOutcome("unknown")
        matches.extend(task for task in tasks if task.get("description") == description)
        token = page.get("nextToken")
        if not token:
            break
        if token in seen or len(seen) >= 100:
            return AdapterOutcome("unknown")
        seen.add(token)
    if len(matches) != 1 or not matches[0].get("taskId"):
        return AdapterOutcome("unknown")
    task = client.get_backlog_task(agentSpaceId=space_id, taskId=matches[0]["taskId"]).get("task") or {}
    return _outcome(run, space_id, task, description)


class InvestigationAdapter:
    async def submit(self, run, manifest, attempt, provider_session):
        space_id, client = _selection(run, manifest, provider_session)
        description = _description(run, manifest, attempt)
        observed = await asyncio.to_thread(client.get_agent_space, agentSpaceId=space_id)
        if (observed.get("agentSpace") or {}).get("agentSpaceId") != space_id:
            raise ValueError("provider space readback differs from pinned binding")
        created = await asyncio.to_thread(
            client.create_backlog_task, agentSpaceId=space_id, taskType="INVESTIGATION",
            title=run.input["devops_input"]["question"][:400], description=description,
            clientToken=attempt.idempotency_token,
        )
        task = created.get("task") or {}
        if task.get("taskId"):
            task = (await asyncio.to_thread(client.get_backlog_task, agentSpaceId=space_id,
                                            taskId=task["taskId"])).get("task") or {}
            return _outcome(run, space_id, task, description)
        return AdapterOutcome("unknown")

    async def reconcile_submit(self, run, attempt, provider_session):
        space_id, client = _selection(run, run.manifest, provider_session)
        return await asyncio.to_thread(_readback, client, run, space_id,
                                       _description(run, run.manifest, attempt))
