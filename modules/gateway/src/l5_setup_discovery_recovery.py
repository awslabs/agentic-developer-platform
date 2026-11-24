"""Retain discovery after an expired reader stopped setup before any effect."""

from datetime import UTC, datetime

from l5_services.models.configuration import ConfigurationReceipt
from l5_services.setup_autofill import digest

from src.l5_setup_autofill import denied
from src.l5_setup_report_recovery import confirmed_setup_result
from src.l5_setup_task_execution import aware, no_active_runs, plan_document
from src.l5_setup_task_scope import prepared_scope


async def expired_reader_proof(backend, draft, evidence):
    await backend.db.refresh(draft)
    saved, task = draft.task, evidence["task"]
    journal = saved.get("execution") or {}
    if (
        task.get("state") != "completed"
        or task.get("input_payload") != saved.get("request")
        or task.get("persona") != "agent-task-gpt-l5-service-setup"
        or set(task.get("tool_grants", [])) != {"l5_setup.inspect", "l5_setup.execute"}
        or evidence["unresolved_setup"]
        or set(journal) != {"phase", "effects", "error", "configuration_revision", "configuration_hash"}
        or journal["phase"] != "discovering"
        or journal["effects"] != {}
        or journal["error"] != {"code": "setup_reader_verification_required", "retryable": False}
    ):
        raise denied("setup_discovery_outcome_unconfirmed")
    call_id, document = confirmed_setup_result(evidence, journal)
    scope = await prepared_scope(
        backend.db, tenant=draft.tenant_id, principal=saved["principal_id"], submit=saved["request"], allow_source_additions=True
    )
    document, context = plan_document(scope, document)
    selected = context["execution"]
    readers = [
        e["value"]
        for e in context["evidence"]
        if e["kind"] == "reader_capabilities" and e["value"].get("resource_arn") == selected["resource_arn"] and e["value"].get("verified") is True
    ]
    if (
        scope.context["current_values"] != draft.values
        or not readers
        or aware(readers[-1]["valid_until"]) > datetime.now(UTC)
        or any(document["values"].get(k) != selected[k] for k in ("resource_arn", "binding_id"))
    ):
        raise denied("setup_discovery_outcome_unconfirmed")
    await no_active_runs(scope)
    configuration, version = await backend.store.current(draft.product_id, draft.project_id, "devops")
    await backend.db.refresh(configuration)
    if (
        configuration.configuration_id != selected["configuration_id"]
        or configuration.owner_id != draft.owner_id
        or configuration.current_revision != selected["configuration_revision"]
        or version.revision != journal["configuration_revision"]
        or version.hash != journal["configuration_hash"]
        or version.hash != selected["configuration_hash"]
        or configuration.handoff_state != "linked"
    ):
        raise denied("setup_configuration_changed")
    receipt_key = (draft.tenant_id, draft.product_id, draft.project_id, "devops", draft.owner_id, "edit", "setup-config-" + context["context_id"])
    if await backend.db.get(ConfigurationReceipt, receipt_key, populate_existing=True) is not None:
        raise denied("setup_discovery_outcome_unconfirmed")
    return {
        "contract": "l5-setup-expired-reader-before-plan-v1",
        "draft_revision": draft.revision,
        "draft_task_sha256": digest(saved),
        "context_id": context["context_id"],
        "source_digest": scope.current_source_digest,
        "call_id": call_id,
        "document": document,
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "configuration_effect": "not_committed",
        "tool_output_available": True,
    }
