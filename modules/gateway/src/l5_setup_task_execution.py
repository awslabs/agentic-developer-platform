"""Task-owned DevOps alarm setup through the ordinary Product backend.

The prepared owner request fixes the workload, source revisions, expiry and any
new alarm definition. A model supplies evidenced values, never credentials or
arbitrary API calls. Each effect is retained before advancing to the next step.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.run import Run
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import validate_document
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from starlette.concurrency import run_in_threadpool

from src.agentauth.routes import require_agent_transport
from src.agentauth.task_agent_runtime import get_task_agent_runtime
from src.agentauth.task_runtime_routes import TaskAttemptBody, authenticate_task_attempt, require_body_attempt, task_runtime
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.agentauth.task_tool_routes import authorize_tool
from src.l5_integration import GatewayConfigurationBackend, publish_l5_work
from src.l5_setup_task_scope import prepared_scope
from src.shared.database import get_db

router = APIRouter(prefix="/internal/v1/agent/task", dependencies=[Depends(require_agent_transport)])
TERMINAL = {"succeeded", "failed", "cancelled", "rejected", "expired"}
RECONCILABLE = {
    "alarm_operation_pending",
    "alarm_readback_pending",
    "alarm_test_outcome_unknown",
    "setup_alarm_transition_not_verified",
    "setup_native_result_not_collected",
    "setup_wait_for_active_investigation",
}


def definition_evidence(evidence):
    """Require executable/configuration evidence, not a README or operator journal."""
    path = PurePosixPath(evidence.get("value", {}).get("path", ""))
    return (
        evidence.get("kind") == "repository_file"
        and evidence.get("value", {}).get("available") is True
        and path.name != ".adp-deploy-state.json"
        and (
            path.suffix.lower() in {".tf", ".tfvars", ".json", ".yaml", ".yml", ".ts", ".js", ".py", ".sh"}
            or path.name in {"Dockerfile", "Makefile", "Procfile"}
        )
    )


def refuse(code, status=409):
    raise HTTPException(status, detail={"code": code})


def aware(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return result.replace(tzinfo=result.tzinfo or UTC)


async def persist(scope, journal, *, commit=True):
    previous = deepcopy(scope.draft.task)
    changed = {**previous, "execution": deepcopy(journal)}
    result = await scope.db.execute(
        update(SetupDraft)
        .where(
            SetupDraft.tenant_id == scope.draft.tenant_id,
            SetupDraft.draft_id == scope.draft.draft_id,
            SetupDraft.task == previous,
        )
        .values(task=changed)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await scope.db.rollback()
        refuse("setup_execution_changed")
    if commit:
        await scope.db.commit()
    # Refresh only after the enclosing configuration edit has committed.
    from sqlalchemy.orm.attributes import set_committed_value

    set_committed_value(scope.draft, "task", changed)


async def release_execution_lease(db, *, tenant, draft_id, request, lease_id):
    """Release only this completed handler's lease, including after Task stop.

    This is cleanup, not execution authority. Read the committed journal after
    rollback and change only its matching lease. Never copy uncommitted effects
    or overwrite a replacement preparation, lease or concurrent journal update.
    """
    await db.rollback()
    draft = await db.get(SetupDraft, (tenant, draft_id), populate_existing=True)
    if draft is None or (draft.task or {}).get("request") != request:
        return False
    previous = deepcopy(draft.task)
    journal = previous.get("execution") or {}
    if (journal.get("lease") or {}).get("id") != lease_id:
        return False
    changed = deepcopy(previous)
    changed["execution"].pop("lease")
    result = await db.execute(
        update(SetupDraft)
        .where(SetupDraft.tenant_id == tenant, SetupDraft.draft_id == draft_id, SetupDraft.task == previous)
        .values(task=changed)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await db.rollback()
        return False
    await db.commit()
    return True


class SetupExecutionBackend(GatewayConfigurationBackend):
    """In-process authority, created only after protected Task authentication."""

    def __init__(self, scope, current, request):
        super().__init__(
            scope.db,
            scope.backend.actor,
            publish=publish_l5_work,
            devops_integration_observer=getattr(request.app.state, "l5_devops_integration_observer", None),
        )
        self.setup_scope, self.check_setup = scope, current

    async def require_setup_owner(self, product_id, project_id, service_id):
        scope = await self.check_setup()
        if service_id != "devops" or (product_id, project_id) != (scope.context["product_id"], scope.context["project_id"]):
            refuse("setup_execution_out_of_scope", 403)
        selected = scope.context["execution"]
        if aware(selected["expires_at"]) <= datetime.now(UTC):
            refuse("setup_execution_expired", 403)
        journal = scope.draft.task.get("execution") or {}
        configuration = await self.db.get(Configuration, (scope.draft.tenant_id, selected["configuration_id"]), populate_existing=True)
        version = (
            await self.db.get(
                ConfigurationVersion, (scope.draft.tenant_id, selected["configuration_id"], configuration.current_revision), populate_existing=True
            )
            if configuration
            else None
        )
        if version is None or version.hash != journal.get("configuration_hash"):
            refuse("setup_configuration_changed")
        self.setup_scope = scope
        return True


async def task_owner(backend, product_id, project_id, service_id):
    return isinstance(backend, SetupExecutionBackend) and await backend.require_setup_owner(product_id, project_id, service_id)


async def no_active_runs(scope):
    selected = scope.context["execution"]
    active = await scope.db.scalar(
        select(Run.run_id)
        .where(
            Run.tenant_id == scope.draft.tenant_id,
            Run.configuration_id == selected["configuration_id"],
            Run.binding_id == selected["binding_id"],
            Run.state.not_in(TERMINAL),
        )
        .limit(1)
    )
    if active:
        refuse("setup_wait_for_active_investigation")


def plan_document(scope, document):
    context = deepcopy(scope.context)
    context["evidence"] += [e for read in scope.draft.task.get("inspections", []) for e in read["evidence"]]
    return validate_document(document, context), context


def document_correction(scope, document):
    """A native tool argument error must not freeze a failed execution journal."""
    try:
        plan_document(scope, document)
    except ValueError:
        return {
            "evidence": [
                {
                    "id": "setup_document_validation",
                    "kind": "setup_document_validation",
                    "value": {
                        "valid": False,
                        "code": "setup_execution_values_invalid",
                        "changes_made": False,
                        "message": "Correct the typed values and evidence sources for the selected capability before requesting execution.",
                    },
                }
            ]
        }
    return None


async def plan(scope, document):
    try:
        document, context = plan_document(scope, document)
    except ValueError:
        refuse("setup_execution_values_invalid", 422)
    selected, values = context["execution"], document["values"]
    if values.get("binding_id") != selected["binding_id"] or values.get("resource_arn") != selected["resource_arn"]:
        refuse("setup_execution_workload_changed")
    target = values["resource_arn"]
    evidence = context["evidence"]
    if not any(e["kind"] == "deployment" and e["value"].get("resource_arn") == target and e["value"].get("exists") is True for e in evidence):
        refuse("setup_live_deployment_evidence_required")
    if context["selection"].get("repository_binding_id") and not any(definition_evidence(e) for e in evidence):
        refuse("setup_repository_definition_required")
    if selected["mode"] == "configure_access":
        from src.l5_setup_access_execution import plan_access

        return await plan_access(scope, document)
    reader = await current_reader(scope, document, evidence)
    from decimal import Decimal

    from src.budget.devops_budget import configuration as budget_configuration
    from src.budget.devops_budget import exposure, require_devops_budget
    from src.budget.native_service_budget import policy_reference

    budget_scope = {"tenant_id": scope.draft.tenant_id, "product_id": scope.context["product_id"], "project_id": scope.context["project_id"]}
    budget = await budget_configuration(scope.db, budget_scope, "daily")
    status = await exposure(scope.db, budget_scope, "daily", datetime.now(UTC))
    version = await scope.db.get(ConfigurationVersion, (scope.draft.tenant_id, selected["configuration_id"], selected["configuration_revision"]))
    if version is None or budget is None or budget.budget_amount_usd < status["exposure_usd"] + Decimal(str(version.settings["limits"]["max_cost"])):
        refuse("setup_investigation_allowance_required")
    budget_ref = policy_reference(budget, scope.context["project_id"])

    async def no_existing_run():
        return None

    await require_devops_budget(scope.db, {**version.settings["limits"], "policy_ref": budget_ref}, budget_scope, datetime.now(UTC), no_existing_run)
    alarms = values.get("alarm_arns", [])
    if len(alarms) > 1 or not alarms and not selected.get("alarm_definition"):
        refuse("setup_select_one_alarm_or_supply_definition")
    journal = deepcopy(scope.draft.task["execution"])
    if journal.get("plan"):
        if journal["plan"]["document"] != document:
            refuse("setup_execution_plan_changed")
        return journal
    journal.update(
        phase="validating",
        plan={"document": document, "reader": reader, "alarm_arn": alarms[0] if len(alarms) == 1 else None, "budget_ref": budget_ref},
    )
    await persist(scope, journal)
    return journal


async def current_reader(scope, document, evidence):
    """Refresh an expired verified reader before committing a setup plan."""
    values = document["values"]
    readers = [
        e["value"]
        for e in evidence
        if e["kind"] == "reader_capabilities" and e["value"].get("resource_arn") == values["resource_arn"] and e["value"].get("verified") is True
    ]
    if not readers:
        refuse("setup_reader_verification_required")
    reader = readers[-1]
    if aware(reader["valid_until"]) <= datetime.now(UTC):
        from src.l5_setup_deployment_reader import inspect_deployment

        observed = await inspect_deployment(scope, {"kind": "reader", "target_id": document["sources"]["resource_arn"]})
        if len(observed) != 1 or observed[0]["kind"] != "reader_capabilities":
            refuse("setup_reader_verification_required")
        refreshed = observed[0]["value"]
        if any(refreshed.get(key) != reader.get(key) for key in ("resource_arn", "telemetry_arn", "role_arn", "operations")):
            refuse("setup_reader_changed")
        reader = refreshed
    if reader.get("verified") is not True or aware(reader["valid_until"]) <= datetime.now(UTC):
        refuse("setup_reader_verification_required")
    if any(reader.get(key) != values.get(key) for key in ("resource_arn", "telemetry_arn", "role_arn")):
        refuse("setup_reader_changed")
    return reader


async def configure(scope, backend, journal):
    from src.l5_backend_devops import DevopsService
    from src.l5_devops_alarm_operations import CreateAlarm, operate
    from src.l5_devops_alarms import read_alarms, receiver_health

    await no_active_runs(scope)
    p, j = scope.context["product_id"], scope.context["project_id"]
    selected = scope.context["execution"]
    service = DevopsService(backend)
    configuration, version = await service.current(p, j)
    binding = await service.binding(configuration, version, selected["binding_id"])
    await receiver_health(service, binding)
    if binding.generation != selected["binding_generation"]:
        refuse("setup_binding_changed")
    alarm = journal["plan"]["alarm_arn"]
    if not alarm:
        if "alarm" not in journal["effects"]:
            result = await operate(
                backend,
                p,
                j,
                binding.binding_id,
                CreateAlarm(configuration_revision=selected["configuration_revision"], **selected["alarm_definition"]),
                "setup-alarm-" + scope.context["context_id"],
            )
            journal["effects"]["alarm"] = result
            await persist(scope, journal)
        alarm = journal["effects"]["alarm"]["alarm_arn"]
    rows = await read_alarms(service, binding, selected["resource_arn"], names=[alarm.split(":alarm:", 1)[1]])
    if len(rows) != 1 or rows[0]["alarm_arn"] != alarm:
        refuse("setup_alarm_changed")
    if not alarm.split(":alarm:", 1)[1].startswith("adp-devops-"):
        refuse("alarm_test_requires_adp_owned_alarm")
    settings = deepcopy(version.settings)
    # Bind the owner's existing feature allowance at its current revision.
    # Budget approval and amount changes remain outside this Task tool.
    settings["limits"]["policy_ref"] = journal["plan"]["budget_ref"]
    manual = [t for t in settings["devops"]["trigger_policies"] if t.get("kind") == "manual" and t.get("capability") == "investigation"]
    if len(manual) != 1:
        refuse("verified_investigation_workload_required")
    manual = manual[0]
    if manual.get("paused") or manual.get("enabled") is not True:
        refuse("investigation_paused")
    sources = settings["devops"].setdefault("incident_sources", [])
    source = next((s for s in sources if s["alarm_arn"] == alarm), None)
    if source:
        trigger = next(
            (
                t
                for t in settings["devops"]["trigger_policies"]
                if t.get("trigger_id") == source["trigger_id"] and t.get("kind") == "native_event" and t.get("capability") == "investigation"
            ),
            None,
        )
        if trigger is None or trigger.get("paused") or trigger.get("enabled") is not True:
            refuse("alarm_source_paused")
    else:
        trigger_id = "setup-" + scope.context["context_id"]
        source = {
            "kind": "cloudwatch_alarm",
            "source_id": trigger_id,
            "trigger_id": trigger_id,
            "alarm_arn": alarm,
            "source_ref": manual["environment_ref"],
            "environment_ref": manual["environment_ref"],
        }
        sources.append(source)
        settings["devops"]["trigger_policies"].append(
            {
                **deepcopy(manual),
                "trigger_id": trigger_id,
                "kind": "native_event",
                "enabled": True,
                "paused": False,
                "severities": ["high"],
                "environment_refs": [manual["environment_ref"]],
            }
        )
    guidance = (
        scope.context["current_values"].get("investigation_guidance")
        or source.get("investigation_guidance")
        or journal["plan"]["document"]["values"].get("investigation_guidance", "")
    )
    capabilities = journal["plan"]["reader"]
    supported = "Read the selected workload and its log events using these verified APIs: " + ", ".join(
        sorted({row["action"] for row in capabilities["operations"]})
    )
    if supported not in guidance:
        if len(supported) + len(guidance) + 2 > 2000:
            refuse("setup_guidance_too_long", 422)
        guidance = supported + ". " + guidance
    if source.get("investigation_guidance") != guidance or source.get("alarm_revision") != rows[0]["alarm_revision"]:
        source.update(investigation_guidance=guidance, alarm_revision=rows[0]["alarm_revision"], enabled_at=datetime.now(UTC).isoformat())
    journal["alarm_arn"], journal["trigger_id"] = alarm, source["trigger_id"]
    journal["phase"] = "configuring"
    await persist(scope, journal)

    async def capture(db, config, changed, receipt):
        await capture_configuration(scope, journal, changed, receipt)

    backend.store.capture_edit_commit = capture
    if settings != version.settings:
        await backend.save(p, j, "devops", settings, "setup-config-" + scope.context["context_id"], None, f'"{version.hash}"')
    journal["phase"] = "authorizing"
    await persist(scope, journal)
    return journal


async def capture_configuration(scope, journal, changed, receipt):
    journal.update(configuration_hash=changed.hash, configuration_revision=changed.revision)
    journal["effects"]["configuration"] = {"revision": changed.revision, "hash": changed.hash, "key": receipt.idempotency_key}
    await persist(scope, journal, commit=False)


async def authorize_execution(scope, backend, journal):
    from src.auth.l5_owner_delegation import GrantRequest, _query, _view, authorize, delegation_scope, revoke_grant
    from src.shared.models.vault import CredentialServiceDelegation

    p, j = scope.context["product_id"], scope.context["project_id"]
    selected = scope.context["execution"]
    # A saved configuration may have committed before the profile handoff response.
    configuration, version = await backend.store.current(p, j, "devops")
    if configuration.handoff_state != "linked":
        await backend.handoff(configuration, version, p, j, "setup-config-" + scope.context["context_id"])
    preview = await delegation_scope(backend, p, j, "devops", selected["binding_id"])
    grants = (
        await scope.db.scalars(
            _query(backend, p, j, "devops").where(
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
                CredentialServiceDelegation.operation_id.is_(None),
            )
        )
    ).all()
    grants = [g for g in grants if (g.execution_scope or {}).get("purpose") != "devops_native_ui"]
    if len(grants) > 1:
        refuse("setup_delegation_conflict")
    if grants and grants[0].execution_scope == preview["scope"]:
        result = _view(grants[0])
    else:
        if grants:
            await no_active_runs(scope)
            prior = selected.get("replace_delegation")
            if not prior or (grants[0].id, grants[0].revision) != (prior["id"], prior["revision"]):
                refuse("setup_delegation_changed")
            await revoke_grant(backend, p, j, "devops", grants[0].id, f'"{grants[0].revision}"')
        result = await authorize(
            backend,
            p,
            j,
            "devops",
            GrantRequest(binding_id=selected["binding_id"], scope_digest=preview["scope_digest"], expires_at=aware(selected["expires_at"])),
            "setup-grant-" + scope.context["context_id"],
            f'"{preview["scope"]["configuration_hash"]}"',
        )
    journal["effects"]["delegation"] = result
    journal["phase"] = "testing"
    await persist(scope, journal)
    return journal


async def advance(scope, backend, journal):
    if scope.context["execution"]["mode"] == "configure_access":
        from src.l5_setup_access_execution import advance_access

        return await advance_access(scope, backend, journal)
    from src.l5_devops_alarm_operations import TestAlarm, operate

    phase = journal["phase"]
    if phase in {"validating", "configuring"}:
        # Atomic capture makes a committed config distinguishable from a failed save.
        if journal["effects"].get("configuration"):
            journal["phase"] = "authorizing"
            await persist(scope, journal)
            return journal
        return await configure(scope, backend, journal)
    if phase == "authorizing":
        return await authorize_execution(scope, backend, journal)
    if phase == "testing":
        selected = scope.context["execution"]
        result = await operate(
            backend,
            scope.context["product_id"],
            scope.context["project_id"],
            selected["binding_id"],
            TestAlarm(configuration_revision=journal["configuration_revision"], alarm_arn=journal["alarm_arn"]),
            "setup-test-" + scope.context["context_id"],
            test=True,
        )
        journal["effects"]["test"] = result
        journal["phase"] = "verifying"
        await persist(scope, journal)
        return journal
    if phase == "verifying":
        from src.l5_setup_execution_results import verify

        return await verify(scope, backend, journal)
    return journal


class ExecutionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["plan", "advance", "status", "stop"]
    document: dict | None = None


class ExecutionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    operation_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    operation: Literal["execute"]
    payload: ExecutionPayload


@router.post("/l5-setup-operation")
async def execute_setup(body: ExecutionBody, request: Request, db=Depends(get_db)):
    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    repo = task_runtime(get_task_agent_runtime()).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    async def current():
        if await authenticate_task_attempt(request) != identity:
            refuse("setup_task_identity_changed", 403)
        authorized = await run_in_threadpool(authorize_tool, repo, policies, identity, "l5_setup.execute")
        scope = await prepared_scope(
            db, tenant=identity.tenant, principal=identity.canonical_principal, submit=deepcopy(authorized["task"]["input_payload"])
        )
        selected = scope.context.get("execution") or {}
        if scope.context.get("discovery", {}).get("version") != 2 or selected.get("mode") not in {"configure_and_test", "configure_access"}:
            refuse("setup_execution_not_authorized", 403)
        if aware(selected["expires_at"]) <= datetime.now(UTC):
            refuse("setup_execution_expired", 403)
        if scope.draft.values != scope.context["current_values"]:
            refuse("setup_draft_edited")
        return scope

    scope = await current()
    backend = SetupExecutionBackend(scope, current, request)
    await backend.require_setup_owner(scope.context["product_id"], scope.context["project_id"], "devops")
    journal = deepcopy(scope.draft.task["execution"])
    continuation = scope.context.get("continuation", {})
    if continuation.get("phase") == "ready" and (
        journal["phase"] != "ready"
        or any(journal.get(key) for key in ("pending", "error", "stopped", "lease"))
        or journal.get("plan", {}).get("document") != continuation.get("document")
    ):
        refuse("setup_completed_result_changed")
    if body.payload.action == "status" or journal["phase"] == "ready" or journal.get("stopped"):
        return {"evidence": [{"id": "setup_execution", "kind": "setup_execution", "value": journal}]}
    if body.payload.action == "plan" and scope.draft.task["request"]["persona"] == "agent-task-gpt-l5-service-setup":
        correction = document_correction(scope, body.payload.document)
        if correction is not None:
            return correction
    lease = journal.get("lease")
    if lease:
        if aware(lease["expires_at"]) > datetime.now(UTC):
            return {"evidence": [{"id": "setup_execution", "kind": "setup_execution", "value": {"phase": journal["phase"], "pending": True}}]}
        refuse("setup_execution_outcome_unconfirmed")
    journal["lease"] = {"id": str(uuid4()), "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}
    lease_id = journal["lease"]["id"]
    await persist(scope, journal)
    cleanup = {
        "tenant": scope.draft.tenant_id,
        "draft_id": scope.draft.draft_id,
        "request": deepcopy(scope.draft.task["request"]),
        "lease_id": lease_id,
    }
    try:
        try:
            if body.payload.action == "stop":
                journal.update(stopped=True, error={"code": "setup_instructions_changed_after_plan", "retryable": False})
            else:
                journal = await plan(scope, body.payload.document) if body.payload.action == "plan" else await advance(scope, backend, journal)
                if journal["phase"] != "access_failed":
                    journal.pop("error", None)
        except HTTPException as error:
            # A native unknown outcome keeps the original phase/operation. The
            # Task can reconcile it; never issue a replacement test.
            await db.rollback()
            scope = await current()
            journal = deepcopy(scope.draft.task["execution"])
            detail = jsonable_encoder(error.detail)
            journal["error"] = (
                {**detail, "retryable": detail.get("code") in RECONCILABLE}
                if isinstance(detail, dict)
                else {"code": "setup_operation_failed", "retryable": False}
            )
        scope = await current()
        if (scope.draft.task.get("execution", {}).get("lease") or {}).get("id") != lease_id:
            refuse("setup_execution_changed")
        await persist(scope, journal)
    finally:
        released = await release_execution_lease(db, **cleanup)
    if not released:
        refuse("setup_execution_changed")
    journal.pop("lease", None)
    return {"evidence": [{"id": "setup_execution", "kind": "setup_execution", "value": journal}]}
