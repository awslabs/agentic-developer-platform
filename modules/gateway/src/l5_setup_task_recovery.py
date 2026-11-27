"""Owner continuation of a setup whose stopped phase has native proof.

Keep original Tasks, receipts and discovery intact. Continuation either retries
an uncommitted configuration, refreshes a reader before the first setup plan,
or reports an already completed investigation. Current ownership, accounting
and native execution gates apply to every supported path.
"""

import json
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from l5_services.models.configuration import ConfigurationReceipt
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import digest, task_request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import update

from src.agentauth.task_recovery_eligibility import inspect_recovery
from src.agentauth.task_tool_policy import codex_tool_name
from src.l5_setup_autofill import denied, options, owner, query, setup_caller, task_status, view
from src.l5_setup_execution_contract import SetupExecutionInput, prepare_execution
from src.l5_setup_task_scope import prepared_scope
from src.tasks.records import payload_digest
from src.tasks.routes import get_store


class ContinueSetup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    prior_task_id: str = Field(pattern=r"^tsk_[0-9a-f-]{36}$")
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=1000)


async def native_configuration_proof(backend, draft, evidence):
    """Recognize only the retained, existing-alarm, pre-edit setup phase."""
    from src.l5_setup_task_execution import no_active_runs, plan_document

    await backend.db.refresh(draft)
    saved = draft.task or {}
    journal = saved.get("execution") or {}
    task = evidence["task"]
    tools = evidence["unresolved_setup"]
    expired_lease = journal.get("lease")
    if expired_lease:
        # inspect_recovery has already proven the Task stopped and accounted.
        # An expired request lease alone never establishes a safe continuation;
        # the exact native pre-commit proof below is still required.
        try:
            expiry = datetime.fromisoformat(expired_lease["expires_at"].replace("Z", "+00:00"))
            if set(expired_lease) != {"id", "expires_at"} or str(UUID(expired_lease["id"])) != expired_lease["id"] or expiry.tzinfo is None:
                raise ValueError()
            if expiry > datetime.now(UTC):
                raise ValueError()
        except (KeyError, TypeError, ValueError, AttributeError):
            raise denied("setup_configuration_outcome_unconfirmed") from None
    if (
        task.get("input_payload") != saved.get("request")
        or task.get("persona") != "agent-task-gpt-l5-service-setup"
        or set(task.get("tool_grants", [])) != {"l5_setup.inspect", "l5_setup.execute"}
        or journal.get("phase") != "configuring"
        or journal.get("effects") != {}
        or journal.get("stopped")
        or len(tools) != 1
        or not (journal.get("plan") or {}).get("alarm_arn")
    ):
        raise denied("setup_configuration_outcome_unconfirmed")
    tool = tools[0]
    try:
        arguments = json.loads(tool["arguments_json"])
        binding = {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        model = next(row for row in evidence["models"] if row["turn_id"] == tool["turn_id"])
        calls = [item for item in model["responses_response"]["output"] if item.get("type") == "function_call"]
        if (
            tool.get("operation_status") != "unknown"
            or tool.get("content") is not None
            or tool.get("automatic_replay_permitted") is not False
            or tool["request_digest"] != payload_digest(binding)
            or arguments != {"action": "run", "document": journal["plan"]["document"]}
            or len(calls) != 1
            or calls[0].get("call_id") != tool["call_id"]
            or calls[0].get("namespace") != "mcp__adp"
            or calls[0].get("name") != codex_tool_name("l5_setup.execute")
            or json.loads(calls[0]["arguments"]) != arguments
        ):
            raise ValueError()
    except (KeyError, ValueError, TypeError, StopIteration):
        raise denied("setup_configuration_outcome_unconfirmed") from None
    scope = await prepared_scope(
        backend.db, tenant=draft.tenant_id, principal=saved["principal_id"], submit=saved["request"], allow_source_additions=True
    )
    await no_active_runs(scope)
    document, _ = plan_document(scope, journal["plan"]["document"])
    selected = scope.context["execution"]
    if (
        selected.get("mode") != "configure_and_test"
        or scope.context["current_values"] != draft.values
        or document["values"].get("alarm_arns") != [journal["plan"]["alarm_arn"]]
    ):
        raise denied("setup_configuration_outcome_unconfirmed")
    configuration, version = await backend.store.current(draft.product_id, draft.project_id, "devops")
    await backend.db.refresh(configuration)
    if (
        configuration.configuration_id != selected["configuration_id"]
        or configuration.owner_id != draft.owner_id
        or configuration.current_revision != selected["configuration_revision"]
        or version.revision != selected["configuration_revision"]
        or version.hash != selected["configuration_hash"]
        or journal["configuration_hash"] != version.hash
        or journal["configuration_revision"] != version.revision
        or configuration.handoff_state != "linked"
    ):
        raise denied("setup_configuration_changed")
    receipt_key = (
        draft.tenant_id,
        draft.product_id,
        draft.project_id,
        "devops",
        draft.owner_id,
        "edit",
        "setup-config-" + scope.context["context_id"],
    )
    if await backend.db.get(ConfigurationReceipt, receipt_key, populate_existing=True) is not None:
        raise denied("setup_configuration_outcome_unconfirmed")
    return {
        "contract": "l5-setup-existing-alarm-before-config-commit-v1",
        "draft_revision": draft.revision,
        "draft_task_sha256": digest(saved),
        "context_id": scope.context["context_id"],
        "call_id": tool["call_id"],
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "configuration_receipt_key": list(receipt_key),
        "configuration_effect": "not_committed",
        "tool_output_available": False,
        "source_digest": scope.current_source_digest,
        **({"expired_execution_lease": deepcopy(expired_lease)} if expired_lease else {}),
    }


async def preview(request, backend, product_id, project_id):
    member, product, project = await owner(backend, product_id, project_id, "devops", "investigation")
    caller = await setup_caller(request, backend)
    draft = await backend.db.scalar(query(backend, product_id, project_id, member.id, "investigation").execution_options(populate_existing=True))
    previous = await task_status(request, backend, draft)
    if not previous or not (
        previous["status"] == "failed" or previous["status"] == "completed" and (draft.task or {}).get("execution", {}).get("phase") == "discovering"
    ):
        raise denied("setup_failed_task_required")

    async def reconcile(evidence):
        if (draft.task or {}).get("execution", {}).get("phase") == "discovering":
            from src.l5_setup_discovery_recovery import expired_reader_proof

            return await expired_reader_proof(backend, draft, evidence)
        if (draft.task or {}).get("execution", {}).get("phase") == "ready":
            from src.l5_setup_report_recovery import completed_setup_proof

            return await completed_setup_proof(backend, draft, evidence)
        return await native_configuration_proof(backend, draft, evidence)

    result = await inspect_recovery(
        get_store().repository,
        task_id=previous["task_id"],
        tenant=caller.tenant_id,
        principal=caller.principal_id,
        setup_reconciler=reconcile,
    )
    if not result["allowed"]:
        raise HTTPException(409, detail=result["blocker"])
    if "setup_reconciliation" not in result["proof"]:
        raise denied("setup_configuration_outcome_unconfirmed")
    scope = await prepared_scope(
        backend.db, tenant=draft.tenant_id, principal=caller.principal_id, submit=draft.task["request"], allow_source_additions=True
    )
    proof = result["proof"]["setup_reconciliation"]
    if (
        scope.current_source_digest != proof["source_digest"]
        or digest(draft.task) != proof["draft_task_sha256"]
        or draft.revision != proof["draft_revision"]
    ):
        raise denied("setup_continuation_changed", 412)
    return draft, scope, product, project, {"prior_task_id": previous["task_id"], "snapshot": digest(result["proof"]), "proof": result["proof"]}


def create_router(backend_dependency):
    router = APIRouter()

    @router.get("/investigation/continuation")
    async def read_continuation(
        product_id: str, project_id: str, service_id: str, request: Request, response: Response, backend=Depends(backend_dependency)
    ):
        if service_id != "devops":
            raise denied("not_found", 404)
        draft, _, _, _, result = await preview(request, backend, product_id, project_id)
        response.headers["Cache-Control"] = "no-store"
        return {**result, "expected_revision": draft.revision, "phase": draft.task["execution"]["phase"], "task_submitted": False}

    @router.post("/investigation/continue")
    async def continue_setup(
        product_id: str,
        project_id: str,
        service_id: str,
        body: ContinueSetup,
        request: Request,
        response: Response,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
        backend=Depends(backend_dependency),
    ):
        if service_id != "devops":
            raise denied("not_found", 404)
        member, product, project = await owner(backend, product_id, project_id, "devops", "investigation")
        await setup_caller(request, backend)
        response.headers["Cache-Control"] = "no-store"
        draft = await backend.db.scalar(query(backend, product_id, project_id, member.id, "investigation").with_for_update())
        request_hash = digest(body.model_dump(mode="json"))
        if draft and (draft.task or {}).get("client_key") == idempotency_key:
            if draft.task.get("input_digest") != request_hash:
                raise denied("idempotency_conflict")
            profile, available, _ = await options(backend, product_id, project_id, product, project)
            return view(draft, "investigation", available, profile, await task_status(request, backend, draft))
        if draft is None or draft.revision != body.expected_revision:
            raise denied("stale_setup_draft", 412)
        draft, scope, product, project, result = await preview(request, backend, product_id, project_id)
        if result["prior_task_id"] != body.prior_task_id or result["snapshot"] != body.snapshot:
            raise denied("setup_continuation_changed", 412)
        original = deepcopy(draft.task)
        context = deepcopy(scope.context)
        context["discovery"]["source_digest"] = scope.current_source_digest
        context["profile_revision"] = scope.profile_revision
        selected = context["execution"]
        report_only = original["execution"]["phase"] == "ready"
        if report_only:
            # Reporting cannot renew execution authority or replace a grant.
            expiry = datetime.fromisoformat(selected["expires_at"].replace("Z", "+00:00"))
            if min(expiry, body.expires_at) <= datetime.now(UTC):
                raise denied("setup_execution_expired")
            renewed = {**selected, "expires_at": min(expiry, body.expires_at).isoformat()}
        else:
            renewed = await prepare_execution(
                backend,
                product_id,
                project_id,
                "investigation",
                SetupExecutionInput(mode="configure_and_test", expires_at=body.expires_at, alarm_definition=selected.get("alarm_definition")),
                context["evidence"],
            )
        if any(renewed.get(key) != value for key, value in selected.items() if key not in {"expires_at", "replace_delegation"}):
            raise denied("setup_configuration_changed")
        if renewed.get("replace_delegation") not in (None, selected.get("replace_delegation")):
            raise denied("setup_delegation_changed")
        context["execution"] = renewed
        context["continuation"] = {
            "contract": "l5.setup-continuation.v1",
            "prior_task_id": body.prior_task_id,
            "phase": original["execution"]["phase"],
            "document": deepcopy(
                result["proof"]["setup_reconciliation"]["document"]
                if original["execution"]["phase"] == "discovering"
                else original["execution"]["plan"]["document"]
            ),
            "completed_reads": [deepcopy(read["query"]) for read in original.get("inspections", [])],
        }
        # Preserve the full inspection history in the draft, but only carry
        # evidence cited by the fixed document into the bounded Task request.
        # The host revalidates against all retained inspections. Re-sending
        # every repository page can exceed admission limits after discovery.
        cited = set(context["continuation"]["document"].get("sources", {}).values())
        context["evidence"] = list(
            {
                e["id"]: e for e in context["evidence"] + [e for r in original.get("inspections", []) for e in r["evidence"] if e["id"] in cited]
            }.values()
        )
        submission = task_request(context, original["request"]["instructions"])
        submission["acceptance_criteria"].append(
            "Read the completed setup journal using continuation.document and return its report. Do not repeat discovery or provider operations."
            if report_only
            else "Continue the retained setup phase using continuation.document; preserve completed discovery. "
            "Refresh expired reader evidence if needed."
        )
        if len(json.dumps(submission).encode()) > 42000:
            raise denied("setup_evidence_too_large", 413)
        history = original.pop("continuations", [])
        if len(history) >= 8:
            raise denied("setup_continuation_limit")
        changed = {
            **original,
            "client_key": idempotency_key,
            "input_digest": request_hash,
            "idempotency_key": "l5-setup-continue-" + str(uuid4()),
            "request": submission,
            "prepared_at": datetime.now(UTC).isoformat(),
            "continuations": history + [{**result, "reason": body.reason, "previous": original}],
        }
        if original["execution"]["phase"] == "discovering":
            if result["proof"]["setup_reconciliation"]["contract"] != "l5-setup-expired-reader-before-plan-v1":
                raise denied("setup_discovery_outcome_unconfirmed")
            changed["execution"] = deepcopy(original["execution"])
            changed["execution"].pop("error")
        if original["execution"].get("lease"):
            if result["proof"]["setup_reconciliation"].get("expired_execution_lease") != original["execution"]["lease"]:
                raise denied("setup_configuration_outcome_unconfirmed")
            changed["execution"] = deepcopy(original["execution"])
            changed["execution"].pop("lease")
        prior_task = deepcopy(draft.task)
        updated = await backend.db.execute(
            update(SetupDraft)
            .where(
                SetupDraft.tenant_id == draft.tenant_id,
                SetupDraft.draft_id == draft.draft_id,
                SetupDraft.revision == body.expected_revision,
                SetupDraft.task == prior_task,
            )
            .values(task=changed, revision=draft.revision + 1)
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            await backend.db.rollback()
            raise denied("setup_continuation_changed", 412)
        await backend.db.commit()
        await backend.db.refresh(draft)
        response.headers["Cache-Control"] = "no-store"
        profile, available, _ = await options(backend, product_id, project_id, product, project)
        return view(draft, "investigation", available, profile, await task_status(request, backend, draft))

    return router
