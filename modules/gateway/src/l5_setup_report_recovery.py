"""Prove an already completed setup for report-only Task continuation."""

import json
from hashlib import sha256

from l5_services.setup_autofill import digest

from src.agentauth.task_tool_policy import codex_tool_name
from src.l5_setup_autofill import denied
from src.l5_setup_execution_results import native_reads
from src.l5_setup_task_scope import prepared_scope
from src.tasks.records import payload_digest


def confirmed_setup_result(evidence, journal, document=None):
    """Bind a saved setup journal to exactly one confirmed native tool call."""
    matches = []
    try:
        for tool in evidence["operations"]:
            if tool.get("tool") != "l5_setup.execute" or tool.get("operation_status") != "confirmed" or tool.get("is_error") is not False:
                continue
            receipt = json.loads(tool["content"])
            values = [e["value"] for e in receipt["result"]["evidence"] if e.get("kind") == "setup_execution"]
            if values != [journal]:
                continue
            binding = {
                key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")
            }
            arguments = json.loads(tool["arguments_json"])
            if set(arguments) != {"action", "document"} or arguments["action"] != "run":
                raise ValueError()
            if document is not None and arguments["document"] != document:
                raise ValueError()
            model = next(row for row in evidence["models"] if row["turn_id"] == tool["turn_id"])
            calls = [c for c in model["responses_response"]["output"] if c.get("type") == "function_call"]
            if (
                tool["request_digest"] != payload_digest(binding)
                or json.loads(tool["arguments_json"]) != arguments
                or len(calls) != 1
                or calls[0].get("call_id") != tool["call_id"]
                or calls[0].get("namespace") != "mcp__adp"
                or calls[0].get("name") != codex_tool_name("l5_setup.execute")
                or json.loads(calls[0]["arguments"]) != arguments
                or not receipt["artifact"].get("artifact_id")
            ):
                raise ValueError()
            matches.append((tool["call_id"], arguments["document"]))
        if len(matches) != 1:
            raise ValueError()
    except (KeyError, TypeError, ValueError, StopIteration):
        raise denied("setup_completed_result_unconfirmed") from None
    return matches[0]


async def completed_setup_proof(backend, draft, evidence):
    await backend.db.refresh(draft)
    saved, task = draft.task, evidence["task"]
    journal = saved.get("execution") or {}
    if (
        task.get("input_payload") != saved.get("request")
        or task.get("persona") != "agent-task-gpt-l5-service-setup"
        or set(task.get("tool_grants", [])) != {"l5_setup.inspect", "l5_setup.execute"}
        or evidence["unresolved_setup"]
        or journal.get("phase") != "ready"
        or any(journal.get(key) for key in ("pending", "error", "stopped", "lease"))
    ):
        raise denied("setup_completed_result_unconfirmed")
    call_id, _ = confirmed_setup_result(evidence, journal, journal["plan"]["document"])
    scope = await prepared_scope(
        backend.db, tenant=draft.tenant_id, principal=saved["principal_id"], submit=saved["request"], allow_source_additions=True
    )
    configuration, version = await backend.store.current(draft.product_id, draft.project_id, "devops")
    await backend.db.refresh(configuration)
    if (
        configuration.configuration_id != scope.context["execution"]["configuration_id"]
        or configuration.owner_id != draft.owner_id
        or configuration.current_revision != journal["configuration_revision"]
        or version.revision != journal["configuration_revision"]
        or version.hash != journal["configuration_hash"]
        or configuration.handoff_state != "linked"
        or scope.context["current_values"] != draft.values
    ):
        raise denied("setup_configuration_changed")
    run = await backend.get_run(draft.product_id, draft.project_id, "devops", journal["run_id"])
    store = await backend.result_store(draft.product_id, draft.project_id, "devops")
    result = await store.get(journal["result_id"])
    reference, contents = await store.artifact(result["evidence_ref"]["artifact_id"])
    report = json.loads(contents)
    findings = await store.findings(result["result_id"])
    if (
        run.state != "succeeded"
        or run.configuration_id != configuration.configuration_id
        or run.binding_id != scope.context["execution"]["binding_id"]
        or run.trigger_id != journal["trigger_id"]
        or run.admission.get("event_id") != journal["event_id"]
        or result["run_id"] != run.run_id
        or reference != journal["report"]
        or sha256(contents).hexdigest() != reference["sha256"]
        or report.get("native_job_ref") != run.native_job_ref
        or report.get("task", {}).get("status") != "COMPLETED"
        or not any(
            r.get("recordType") in {"investigation_summary", "investigation_summary_md"} and r.get("content")
            for r in report.get("journal_records", [])
        )
        or native_reads(report, scope.context["execution"]["resource_arn"], journal["plan"]["document"]["values"]["telemetry_arn"])
        != ["logs", "workload"]
        or len(findings) != result["finding_count"]
        or len(findings) != journal["finding_count"]
    ):
        raise denied("setup_completed_result_unconfirmed")
    return {
        "contract": "l5-setup-completed-report-v1",
        "draft_revision": draft.revision,
        "draft_task_sha256": digest(saved),
        "context_id": scope.context["context_id"],
        "call_id": call_id,
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "run_id": run.run_id,
        "result_id": result["result_id"],
        "report_sha256": reference["sha256"],
        "finding_count": len(findings),
        "source_digest": scope.current_source_digest,
        "tool_output_available": True,
        "provider_operations_permitted": False,
    }
