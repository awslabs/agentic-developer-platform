"""Task-owned reader installation using the ordinary consent/binding APIs.

Preparation fixes the complete scope before the Task starts. The model cannot
add IAM actions, broaden a resource or replace another association. This mode
verifies access only; it neither activates a configuration nor starts a run.
"""

from copy import deepcopy

from fastapi import HTTPException
from sqlalchemy import select


def reject(code):
    raise HTTPException(409, detail={"code": code})


async def repeatable_access_failure(backend, draft, prior):
    """A new owner request may follow a completed, pre-association failure.

    This never resumes a failed/refused Task or clears an uncertain mutation.
    The original Task, consent and native operation must all be closed; the
    new preparation rechecks its sources and issues its own bounded authority.
    """
    from l5_services.devops.resource_scope import ResourceSelection
    from l5_services.models.binding import Binding
    from l5_services.models.devops_space import DevopsSpaceIntent
    from l5_services.models.setup import BindingOperation, SetupWork

    from src.shared.models.vault import CredentialServiceDelegation

    saved = draft.task or {}
    journal = saved.get("execution") or {}
    selected = saved.get("request", {}).get("inputs", {}).get("l5_setup", {}).get("execution", {})
    effects = journal.get("effects") or {}
    if (
        (prior or {}).get("status") != "completed"
        or selected.get("mode") != "configure_access"
        or journal.get("phase") != "access_failed"
        or any(journal.get(k) for k in ("lease", "pending", "stopped"))
        or effects.get("consent_closed") is not True
        or len(saved.get("previous_access_attempts", [])) >= 8
    ):
        return False
    grant = effects.get("delegation") or {}
    consent = await backend.db.get(CredentialServiceDelegation, grant.get("delegation_id"), populate_existing=True)
    operation_id = effects.get("resource_verification", {}).get("operation_id")
    operation = await backend.db.get(BindingOperation, (draft.tenant_id, operation_id), populate_existing=True)
    binding = await backend.db.get(Binding, (draft.tenant_id, selected["binding_id"]), populate_existing=True)
    if (
        consent is None
        or consent.revoked_at is None
        or consent.revision != grant.get("revision", 0) + 1
        or consent.execution_scope != grant.get("execution_scope")
        or operation is None
        or operation.action != "check"
        or operation.state not in {"blocked", "failed"}
        or operation.binding_id != selected["binding_id"]
        or binding is None
        or binding.configuration_id != selected["configuration_id"]
        or binding.generation != selected["binding_generation"] + 1
    ):
        return False
    works = (
        await backend.db.scalars(
            select(SetupWork)
            .where(SetupWork.tenant_id == draft.tenant_id, SetupWork.operation_id == operation_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    # Completed work retains its historical lease owner. Completion fences all
    # further credential acquisition; a blocked or unfinished row is not proof.
    if not works or any(w.completed_at is None or w.dispatch_owner for w in works):
        return False
    receipts = (
        await backend.db.scalars(
            select(DevopsSpaceIntent)
            .where(
                DevopsSpaceIntent.tenant_id == draft.tenant_id,
                DevopsSpaceIntent.selection["binding_id"].as_string() == selected["binding_id"],
                DevopsSpaceIntent.native_space_id == (binding.native_resource_ref or {}).get("record_id"),
            )
            .order_by(DevopsSpaceIntent.configuration_revision.desc())
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if not receipts or len(receipts) > 1 and receipts[0].configuration_revision == receipts[1].configuration_revision:
        return False
    observed = receipts[0].resource_observation or {}
    return (
        observed.get("status") == "blocked"
        and observed.get("scope_fingerprint") == ResourceSelection(**selected["resource_selection"]).fingerprint()
        and (observed.get("association_journal") or {}).get("state") == "not_submitted"
    )


async def prepare_access(backend, configuration, version, binding, request, evidence):
    from l5_services.models.run import Run

    from src.l5_setup_task_execution import TERMINAL

    selected = request.resource_access
    if version.settings.get("enabled") or request.alarm_definition or selected is None or not selected.manage_role:
        reject("setup_access_requires_disabled_managed_selection")
    if version.settings["devops"].get("paused"):
        reject("investigation_paused")
    if not any(
        e["kind"] == "investigation_target"
        and all(e["value"].get(k) == getattr(selected, k) for k in ("workload_kind", "resource_arn", "telemetry_arn"))
        for e in evidence
    ):
        reject("setup_execution_workload_changed")
    if await backend.db.scalar(
        select(Run.run_id)
        .where(
            Run.tenant_id == configuration.tenant_id,
            Run.configuration_id == configuration.configuration_id,
            Run.binding_id == binding.binding_id,
            Run.state.not_in(TERMINAL),
        )
        .limit(1)
    ):
        reject("setup_wait_for_active_investigation")
    prepared = await backend.devops_resource_selection(
        configuration.product_id, configuration.project_id, binding.binding_id, selected.model_dump(), f'"{version.hash}"'
    )
    return {
        "mode": "configure_access",
        "expires_at": request.expires_at.isoformat(),
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "binding_id": binding.binding_id,
        "binding_generation": binding.generation,
        "binding_revision": binding.revision,
        "resource_arn": selected.resource_arn,
        "resource_selection": prepared["resource_selection"],
        "installation_inputs": prepared["installation_inputs"],
    }


async def plan_access(scope, document):
    from src.l5_setup_task_execution import no_active_runs, persist

    await no_active_runs(scope)
    selected = scope.context["execution"]["resource_selection"]
    values = document["values"]
    if (
        any(values.get(k) != selected[k] for k in ("workload_kind", "resource_arn", "telemetry_arn"))
        or values.get("reader_mode") != "managed"
        or "role_arn" in values
        or (values.get("access_profile") == "diagnostics") != selected.get("diagnostic_access", False)
    ):
        reject("setup_execution_access_changed")
    journal = deepcopy(scope.draft.task["execution"])
    if journal.get("plan"):
        if journal["plan"]["document"] != document:
            reject("setup_execution_plan_changed")
        return journal
    journal.update(phase="authorizing", plan={"document": document}, message="Preparing the selected workload reader and diagnostic access.")
    await persist(scope, journal)
    return journal


async def advance_access(scope, backend, journal):
    from src.auth.l5_owner_delegation import GrantRequest, authorize, delegation_scope, revoke_grant
    from src.l5_setup_task_execution import aware, no_active_runs, persist

    await backend.require_setup_owner(scope.context["product_id"], scope.context["project_id"], "devops")
    await no_active_runs(scope)
    selected = scope.context["execution"]
    p, j = scope.context["product_id"], scope.context["project_id"]
    key = "setup-access-" + scope.context["context_id"]
    if journal["phase"] == "authorizing":
        arguments = dict(
            binding_id=selected["binding_id"],
            for_control=True,
            control_action="devops_resource_verification",
            resource_selection=selected["resource_selection"],
        )
        preview = await delegation_scope(backend, p, j, "devops", **arguments)
        grant = await authorize(
            backend,
            p,
            j,
            "devops",
            GrantRequest(**arguments, scope_digest=preview["scope_digest"], expires_at=aware(selected["expires_at"])),
            key + "-grant",
            f'"{selected["configuration_hash"]}"',
        )
        journal["effects"]["delegation"] = grant
        journal.update(phase="configuring", message="Access authorized for the exact reviewed workload. Installing and verifying its reader.")
        await persist(scope, journal)
        return journal
    if journal["phase"] == "configuring":
        # Same key/body/ETag after a lost response; start_binding reconciles its
        # retained intent before checking a changed binding revision.
        operation = await backend.start_binding(
            p,
            j,
            "devops",
            {
                "action": "check",
                "configuration_revision": selected["configuration_revision"],
                "binding_id": selected["binding_id"],
                "resource_selection": selected["resource_selection"],
            },
            key,
            f'"{selected["binding_revision"]}"',
        )
        journal["effects"]["resource_verification"] = {"operation_id": operation.operation_id}
        journal.update(phase="verifying", message="AWS reader verification is running. Waiting for the original operation.")
        await persist(scope, journal)
        return journal
    if journal["phase"] == "verifying":
        operation = await backend.get_binding_operation(p, j, "devops", journal["effects"]["resource_verification"]["operation_id"])
        if operation.state not in {"succeeded", "blocked", "failed"}:
            return journal
        if operation.state != "succeeded":
            journal["verification_failure"] = {"code": "setup_resource_verification_failed", "gaps": operation.gaps, "retryable": False}
        else:
            policy = await backend.devops_access_policy(p, j, selected["binding_id"])
            observed = policy["document"]["resource_observation"]
            if observed["resource_selection"] != selected["resource_selection"]:
                reject("setup_execution_access_changed")
            journal["effects"]["access_policy"] = {"policy_ref": policy["policy_ref"], "observations": observed["observations"]}
        journal["phase"] = "cleaning_access"
        await persist(scope, journal)
    if journal["phase"] == "cleaning_access":
        from src.shared.models.vault import CredentialServiceDelegation

        grant = journal["effects"]["delegation"]
        current = await scope.db.get(CredentialServiceDelegation, grant["delegation_id"], populate_existing=True)
        if current is None or current.execution_scope != grant["execution_scope"]:
            reject("setup_access_consent_changed")
        if current.revoked_at is None:
            await revoke_grant(backend, p, j, "devops", grant["delegation_id"], f'"{grant["revision"]}"')
        elif current.revision != grant["revision"] + 1:
            reject("setup_access_consent_changed")
        journal["effects"]["consent_closed"] = True
        if journal.get("verification_failure"):
            journal["error"] = journal["verification_failure"]
        journal["phase"] = "access_failed" if journal.get("verification_failure") else "ready"
        journal["message"] = (
            "Reader verification failed; the original operation and exact gaps are retained."
            if journal.get("error")
            else "Workload reader and selected diagnostic reads verified. No investigation was started."
        )
        await persist(scope, journal)
    return journal
