"""Resume one owner-requested scan of a proven, published Continuum fix.

Every external effect has a persisted input and an ordinary API idempotency key.
The workflow never treats a Task assertion, client commit, or expired scan grant
as authority. Source pins, configuration and consent use their normal CAS paths.
"""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import HTTPException, Response
from l5_services.continuum_admission import TERMINAL, _reservation
from l5_services.continuum_attempts import resolve_row
from l5_services.continuum_authority import STEPS, effective_workflow, epochs
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.configuration import Configuration
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.well_architected_sources import canonical_source
from sqlalchemy import select

from src.l5_security_remediation_readiness import ensure_ready, require_consent_window


def conflict(code, message):
    return HTTPException(409, detail={"code": code, "message": message})


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def step_key(plan, step):
    return digest({"rescan": plan["idempotency_key"], "step": step})


def transition(settings, project_configuration, original, candidate, binding_id):
    """Change only the selected repository revision, retaining all other choices."""
    if candidate == original or any(candidate.get(k) != v for k, v in original.items() if k != "record_revision"):
        raise conflict("remediation_rescan_scope_mismatch", "The validated revision must belong to the original repository.")
    if settings.get("enabled") is not True or "vulnerability_remediation" not in settings.get("capabilities", []):
        raise conflict("configuration_disabled", "The existing Security configuration must permit vulnerability remediation.")
    sources = settings.get("source_refs") or []
    repositories = (project_configuration.get("basic") or {}).get("repositories") or []
    if (
        sources.count(original) != 1
        or sum(canonical_source(item) == original for item in repositories) != 1
        or candidate in sources
        or any(canonical_source(item) == candidate for item in repositories)
    ):
        raise conflict("remediation_source_changed", "The saved source changed since this scan; review the current selection.")
    triggers = [
        t
        for t in settings.get("triggers", [])
        if t.get("kind") == "manual"
        and t.get("enabled") is True
        and t.get("capability") == "vulnerability_remediation"
        and t.get("binding_id") == binding_id
        and t.get("source_refs") == [original]
    ]
    if len(triggers) != 1:
        raise conflict("remediation_trigger_changed", "Select exactly one enabled manual trigger for the original source and binding.")
    choices = deepcopy(settings)
    choices.pop("profile_ref", None)
    choices["source_refs"] = [deepcopy(candidate if item == original else item) for item in sources]
    for trigger in choices.get("triggers", []):
        if "source_refs" in trigger:
            trigger["source_refs"] = [deepcopy(candidate if item == original else item) for item in trigger["source_refs"]]
    overrides = choices.setdefault("overrides", [])
    selected_override = next((item for item in overrides if item["field"] == "source_refs"), None)
    if selected_override is None:
        overrides.append(
            {"field": "source_refs", "value": deepcopy(choices["source_refs"]), "reason": "Verify the validated Continuum remediation PR revision."}
        )
    else:
        selected_override["value"] = deepcopy(choices["source_refs"])
    project = deepcopy(project_configuration)
    project["basic"]["repositories"] = [
        {**item, "record_revision": candidate["record_revision"]} if canonical_source(item) == original else deepcopy(item) for item in repositories
    ]
    return choices, project


_UNSET = object()


class Journal:
    def __init__(self, backend, result_id, artifact_id, *, attempt_id=None):
        self.backend = backend
        self.key = (backend.actor.org_id, result_id, artifact_id)
        self.attempt_id = attempt_id
        self._epoch = _UNSET

    def pin_epoch(self, workflow):
        saved = epochs(workflow)
        current = saved[-1]["request_hash"] if saved else None
        if self._epoch is _UNSET:
            self._epoch = current
        elif self._epoch != current:
            raise conflict("remediation_authorization_changed", "The scan authorization changed during this operation; resume its retained workflow.")

    async def row(self, *, read_only=False):
        from src.l5_continuation_context import fence

        await fence(self.backend.db, read_only=read_only)
        _, row, _ = await resolve_row(self.backend.db, self.key, self.backend.actor.user_id, attempt_id=self.attempt_id, write=True)
        self.pin_epoch(row.receipt.get("rescan_workflow") or {})
        return row

    async def read(self):
        row = await self.row(read_only=True)
        result = effective_workflow(row.receipt.get("rescan_workflow") or {})
        await self.backend.db.commit()
        return result

    async def mode(self):
        """Choose under the receipt lock; never relabel an existing workflow."""
        from src.auth.l5_continuum_scope import MODE

        row = await self.row()
        receipt = deepcopy(row.receipt)
        workflow = receipt.get("rescan_workflow")
        if workflow is None:
            if any(
                receipt.get(name) is not None
                for name in (
                    "candidate_run_id",
                    "candidate_result_id",
                    "candidate_run_state",
                    "verified_revision",
                    "merge",
                    "merge_workflow",
                )
            ):
                await self.backend.db.commit()
                return None
            workflow = {"schema_version": "1.0", "mode": MODE}
            receipt["rescan_workflow"] = workflow
            row.receipt, row.updated_at = receipt, datetime.now(UTC)
        result = workflow.get("mode")
        await self.backend.db.commit()
        return result

    async def once(self, name, value):
        row = await self.row()
        receipt = deepcopy(row.receipt)
        workflow = receipt.setdefault("rescan_workflow", {"schema_version": "1.0"})
        renewals = epochs(workflow)
        if renewals and name in STEPS:
            workflow = renewals[-1]["workflow"]
        # Another caller can finish the same stage while provider I/O is in
        # flight. Retain its original inputs, including expiries and CAS pins.
        if name not in workflow:
            workflow[name] = deepcopy(value)
            row.receipt, row.updated_at = receipt, datetime.now(UTC)
        result = deepcopy(workflow[name])
        await self.backend.db.commit()
        return result


async def initial_state(backend, product_id, project_id, run, plan):
    from src.auth.l5_owner_delegation import _owner
    from src.products.models import ProductSourceBinding
    from src.products.routes import scoped_product

    configuration, version = await _owner(backend, product_id, project_id, "security")
    if configuration.configuration_id != run.configuration_id:
        raise HTTPException(404, detail={"code": "not_found"})
    settings = deepcopy(version.settings)
    for field in ("connection_ref", "continuum", "limits", "exclusions", "classification", "visibility"):
        default = [] if field == "exclusions" else None
        historical = run.admission.get(field, default)
        if field == "visibility":
            historical = run.admission["scope"].get(field, historical)
        if settings.get(field, default) != historical:
            raise conflict(
                "remediation_policy_changed", "The scan's provider, source exclusions or execution policy changed; review before rescanning."
            )
    if settings["limits"]["deadline_seconds"] >= 86400:
        raise conflict(
            "remediation_deadline_too_long",
            "The verification scan deadline must be shorter than the 24-hour execution authorization limit.",
        )
    original = run.input["sources"][0]
    _, product, project = await scoped_product(backend.db, backend.actor, product_id, project_id)
    source_anchor = original
    target = None
    if run.input.get("continuum_target") is not None:
        from src.auth import l5_continuum_branch_scope as branch

        target = await branch.resolve(
            backend.db,
            tenant_id=run.tenant_id,
            product_id=product_id,
            project_id=project_id,
            owner_id=backend.actor.user_id,
            ref=run.input[branch.TARGET],
        )
        if run.admission.get(branch.TARGET) != target or target["source_ref"] != original:
            raise branch.denied()
        source_anchor = target["original_source_ref"]
    choices, project_configuration = transition(settings, project.configuration or {}, source_anchor, plan["source_ref"], plan["binding_id"])
    if plan.get("rescan_coverage"):
        expanded = plan["rescan_coverage"]
        if expanded["source_ref"] != original or expanded["original_exclusions"] != settings.get("exclusions", []):
            raise conflict("remediation_replan_scope_unconfirmed", "The sealed verification scope differs from its original scan.")
        choices["exclusions"] = deepcopy(expanded["exclusions"])
    rows = (
        await backend.db.scalars(
            select(ProductSourceBinding).where(
                ProductSourceBinding.tenant_id == backend.actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.installation_id == original["source_connection_id"],
                ProductSourceBinding.native_id == original["record_id"],
                ProductSourceBinding.kind == "repository",
                ProductSourceBinding.provider == "github",
                ProductSourceBinding.unlinked_at.is_(None),
                ProductSourceBinding.status.in_(("healthy", "degraded")),
            )
        )
    ).all()
    if (
        len(rows) != 1
        or ((rows[0].observed or {}).get("source_revision") or (rows[0].desired or {}).get("source_revision")) != source_anchor["record_revision"]
    ):
        raise conflict("remediation_source_changed", "The current repository binding no longer matches the original scan.")
    explicit_fields = {"source_refs", "exclusions"} if plan.get("rescan_coverage") else {"source_refs"}
    return {
        "plan_sha256": digest(plan),
        **({"continuum_target": target} if target else {}),
        "profile_revision": product.revision,
        "source_binding_id": rows[0].id,
        "source_binding_generation": rows[0].generation,
        "configuration_id": configuration.configuration_id,
        "configuration_hash": version.hash,
        "configuration_revision": version.revision,
        "choices": {k: v for k, v in choices.items() if k not in set(version.inherited_fields or []) - explicit_fields},
        "desired_settings": choices,
        "project_configuration": project_configuration,
    }


async def check_idle(backend, product_id, project_id, run):
    """A source revision transition must not fence another active Security run."""
    active = await backend.db.scalar(
        select(Run.run_id)
        .where(
            Run.tenant_id == backend.actor.org_id,
            Run.product_id == product_id,
            Run.project_id == project_id,
            Run.service_id == "security",
            Run.configuration_id == run.configuration_id,
            Run.state.not_in(TERMINAL),
        )
        .limit(1)
    )
    if active is not None:
        raise conflict("remediation_service_busy", "Wait for the current Security run before advancing its source revision.")
    scans = (
        await backend.db.execute(
            select(Run, WorkerAttempt)
            .outerjoin(
                WorkerAttempt,
                ((WorkerAttempt.tenant_id == Run.tenant_id) & (WorkerAttempt.run_id == Run.run_id) & (WorkerAttempt.operation == "submit")),
            )
            .where(
                Run.tenant_id == backend.actor.org_id,
                Run.product_id == product_id,
                Run.project_id == project_id,
                Run.service_id == "security",
                Run.configuration_id == run.configuration_id,
                Run.input["capability"].as_string() == "vulnerability_remediation",
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if any(_reservation(scan, attempt) is not None for scan, attempt in scans):
        raise conflict("remediation_service_busy", "Reconcile unsettled native work before advancing the Security source revision.")


async def retire_original_consent(backend, product_id, project_id, run, journal):
    """Retire only this completed scan's exact parent, never an unrelated grant."""
    from src.auth.l5_owner_delegation import _query, revoke_grant
    from src.shared.models.vault import CredentialServiceDelegation

    saved = (await journal.read()).get("retired_consent")
    if saved is not None:
        return
    await check_idle(backend, product_id, project_id, run)
    grants = (
        await backend.db.scalars(
            _query(backend, product_id, project_id, "security").where(
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
            )
        )
    ).all()
    if not grants:
        await journal.row()
        await backend.db.get(Configuration, (backend.actor.org_id, run.configuration_id), with_for_update=True, populate_existing=True)
        await check_idle(backend, product_id, project_id, run)
        await journal.once("retired_consent", {"status": "no_active_parent"})
        return
    child = await backend.db.get(CredentialServiceDelegation, run.admission["delegation_id"], populate_existing=True)
    if len(grants) != 1 or child is None or child.parent_delegation_id != grants[0].id:
        raise conflict("remediation_authority_conflict", "Another active Security delegation exists; it cannot be replaced by this remediation.")
    grant = grants[0]
    intent = await journal.once("retire_consent_input", {"id": grant.id, "revision": grant.revision})
    if intent != {"id": grant.id, "revision": grant.revision}:
        raise conflict("remediation_authority_conflict", "The original execution delegation changed.")
    # Paid admission holds this same configuration lock when it commits a run.
    # Recheck after the durable intent (which commits) and keep this fence until
    # revoke_grant commits, so a just-admitted run cannot lose its authority.
    await journal.row()
    await backend.db.get(Configuration, (backend.actor.org_id, run.configuration_id), with_for_update=True, populate_existing=True)
    await check_idle(backend, product_id, project_id, run)
    # A different capability may still need this same parent even when it does
    # not reserve a paid Continuum scan. Preserve its authority, including after
    # a local terminal state, until native work is no longer unresolved.
    await backend.db.get(CredentialServiceDelegation, grant.id, with_for_update=True, populate_existing=True)
    dependent = await backend.db.scalar(
        select(Run.run_id)
        .join(
            CredentialServiceDelegation,
            (CredentialServiceDelegation.tenant_id == Run.tenant_id) & (CredentialServiceDelegation.id == Run.admission["delegation_id"].as_string()),
        )
        .outerjoin(
            WorkerAttempt,
            (WorkerAttempt.tenant_id == Run.tenant_id) & (WorkerAttempt.run_id == Run.run_id) & (WorkerAttempt.operation == "submit"),
        )
        .where(
            Run.tenant_id == backend.actor.org_id,
            Run.product_id == product_id,
            Run.project_id == project_id,
            Run.service_id == "security",
            (CredentialServiceDelegation.parent_delegation_id == grant.id) | (CredentialServiceDelegation.id == grant.id),
            Run.state.not_in(TERMINAL) | (Run.provider_state == "unknown") | WorkerAttempt.status.in_(("prepared", "outcome_unknown")),
        )
        .limit(1)
    )
    if dependent is not None:
        raise conflict("remediation_authority_busy", "Reconcile unresolved Security work that shares this execution consent before retiring it.")
    await revoke_grant(backend, product_id, project_id, "security", grant.id, f'"{grant.revision}"')
    await journal.once("retired_consent", {"status": "revoked", "delegation_id": grant.id})


async def refresh_configuration(backend, product_id, project_id, initial, plan, journal):
    saved = (await journal.read()).get("configuration")
    configuration, current = await backend.current(product_id, project_id, "security")

    async def complete_handoff():
        if configuration.handoff_state != "linked":
            from src.l5_continuation_context import fence

            await fence(backend.db)
            result = await backend.handoff(configuration, current, product_id, project_id, step_key(plan, "configuration"))
            if result.get("handoff_state") != "linked":
                raise conflict(
                    "remediation_configuration_handoff_pending",
                    "The saved Security configuration is waiting for its Product link. Resume to retry that link before scanning.",
                )
        return await journal.once("configuration", {"revision": current.revision, "hash": current.hash})

    if saved is not None:
        if (current.revision, current.hash) != (saved["revision"], saved["hash"]):
            raise conflict(
                "remediation_configuration_changed", "The Security configuration changed during remediation; no settings were overwritten."
            )
        return await complete_handoff()
    current_choices = {k: v for k, v in current.settings.items() if k != "profile_ref"}
    # Recover a successful refresh whose response was lost. No second edit and
    # no overwriting subsequent edits. The only accepted successor is our input.
    if current.revision == initial["configuration_revision"] + 1 and current_choices == initial["desired_settings"]:
        return await complete_handoff()
    if current.hash != initial["configuration_hash"] or current.revision != initial["configuration_revision"]:
        raise conflict("remediation_configuration_changed", "The Security configuration changed during remediation; no settings were overwritten.")
    profile = await backend.profile(product_id, project_id)
    _, reference, _ = await backend.profile_inputs(profile, product_id, project_id, "security")
    request = await journal.once("refresh_input", {"profile_ref": reference, "if_match": f'"{current.hash}"'})
    from src.l5_continuation_context import fence

    await fence(backend.db)
    result = await backend.refresh(
        product_id, project_id, "security", request["profile_ref"], step_key(plan, "configuration"), request["if_match"], choices=initial["choices"]
    )
    configuration, current = await backend.current(product_id, project_id, "security")
    if (current.revision, current.hash) != (result["revision"], result["hash"]):
        raise conflict("remediation_configuration_changed", "The Security configuration changed during remediation; no settings were overwritten.")
    return await complete_handoff()


async def new_consent(backend, product_id, project_id, plan, journal):
    from src.auth.l5_owner_delegation import GrantRequest, authorize, delegation_scope

    workflow = await journal.read()
    _, version = await backend.current(product_id, project_id, "security")
    deadline = version.settings["limits"]["deadline_seconds"]
    if "delegation" in workflow:
        require_consent_window(workflow["delegation"], deadline)
        return
    if "readiness_delegation" in workflow:
        # The normal control grant is pinned to the generation established by
        # its check, so it also supplies normal work authority at that generation.
        require_consent_window(workflow["readiness_delegation"], deadline)
        await journal.once("delegation", workflow["readiness_delegation"])
        return
    request = workflow.get("delegation_input")
    if request is None:
        from src.auth import l5_continuum_scope as continuum

        verification = ((workflow.get("initial") or {}).get(continuum.CONSENT) or {}).get("selector")
        preview = await delegation_scope(
            backend,
            product_id,
            project_id,
            "security",
            binding_id=plan["binding_id"],
            **({continuum.CONSENT: verification} if verification is not None else {}),
        )
        lifetime = min(86400, max(3600, deadline + 300))
        from src.l5_continuation_context import deadline as continuation_deadline

        expires = datetime.now(UTC) + timedelta(seconds=lifetime)
        if continuation_deadline() is not None:
            expires = min(expires, continuation_deadline())
        request = await journal.once(
            "delegation_input",
            {
                "scope_digest": preview["scope_digest"],
                "binding_id": plan["binding_id"],
                "expires_at": expires.isoformat(),
                "if_match": f'"{preview["scope"]["configuration_hash"]}"',
                **({continuum.CONSENT: verification} if verification is not None else {}),
            },
        )
    require_consent_window(request, deadline)
    body = GrantRequest.model_validate({k: v for k, v in request.items() if k != "if_match"})
    from src.l5_continuation_context import fence

    await fence(backend.db)
    result = await authorize(backend, product_id, project_id, "security", body, step_key(plan, "delegation"), request["if_match"])
    await journal.once("delegation", {"delegation_id": result["delegation_id"], "expires_at": result["expires_at"]})


async def retained_run(backend, product_id, project_id, plan, run_input):
    """Recover a submitted run without requiring its now-expired admission grant."""
    receipt = await backend.db.get(
        RunReceipt,
        (backend.actor.org_id, product_id, project_id, "security", backend.actor.user_id, "submit", plan["idempotency_key"]),
        populate_existing=True,
    )
    if receipt is None:
        return None
    run = await backend.get_run(product_id, project_id, "security", receipt.run_id)
    if run.input != run_input:
        raise conflict("idempotency_conflict", "The retained scan request does not match this validated revision.")
    return run


async def start(backend, product_id, project_id, result_id, artifact_id, *, attempt_id=None):
    from l5_services.security_remediation import inspect, rescan_plan, selection

    # A server-owned repair advances only under its retained controller lease.
    # Manual starts must not race owner renewal between journal commits and the
    # final source-capture/admission boundary.
    from src.l5_continuation_context import fence
    from src.products.repository_pin import repin
    from src.products.routes import ProjectPatch, update_project

    _, retained, _ = await resolve_row(
        backend.db,
        (backend.actor.org_id, result_id, artifact_id),
        backend.actor.user_id,
        attempt_id=attempt_id,
    )
    pointer = retained.receipt.get("continuation") or {}
    if pointer.get("mode") == "server":
        active = await fence(backend.db)
        if active is None or active.id != pointer.get("operation_id"):
            raise conflict(
                "remediation_continuation_owned",
                "The retained server controller owns this verification scan; read its status or renew its authorization.",
            )
    selector = {"attempt_id": attempt_id} if attempt_id is not None else {}
    store = await backend.result_store(product_id, project_id, "security")
    receipt = await rescan_plan(store, result_id, artifact_id, **selector)
    if receipt.get("auto_rescan") is not True:
        raise conflict("remediation_rescan_not_requested", "Start or resume repair with verification before launching a scan.")
    plan = receipt["rescan_plan"]
    _, original_run, _ = await selection(store, result_id, artifact_id)
    journal = Journal(backend, result_id, artifact_id, attempt_id=attempt_id)
    workflow = await journal.read()
    from src.auth import l5_continuum_scope as continuum

    mode = await journal.mode()
    if mode == continuum.MODE:
        from src.l5_security_continuum_verification import start as start_detached

        return await start_detached(backend, product_id, project_id, result_id, artifact_id, receipt, original_run, journal, attempt_id=attempt_id)
    if mode is not None or original_run.input.get("continuum_target") is not None:
        raise conflict("remediation_rescan_mode_changed", "Unknown verification mode cannot advance source or scans.")
    if workflow.get("run_input"):
        existing = await retained_run(backend, product_id, project_id, plan, workflow["run_input"])
        if existing is not None:
            current = await backend.result_store(product_id, project_id, "security")
            return await inspect(current, result_id, artifact_id, candidate_run_id=existing.run_id, **selector)
    initial = workflow.get("initial")
    if initial is None:
        initial = await journal.once("initial", await initial_state(backend, product_id, project_id, original_run, plan))
    if initial["plan_sha256"] != digest(plan):
        raise conflict("remediation_publication_changed", "The validated publication changed; the saved scan plan cannot be replaced.")
    await retire_original_consent(backend, product_id, project_id, original_run, journal)
    workflow = await journal.read()
    if "source" not in workflow:
        from src.l5_continuation_context import fence

        await fence(backend.db)
        await check_idle(backend, product_id, project_id, original_run)
        result = await repin(
            backend.db,
            backend.actor,
            product_id=product_id,
            project_id=project_id,
            binding_id=initial["source_binding_id"],
            source_revision=plan["source_ref"]["record_revision"],
            expected_revision=initial["profile_revision"],
            idempotency_key=step_key(plan, "source"),
        )
        await journal.once("source", result)
    workflow = await journal.read()
    if "profile" not in workflow:
        from src.l5_continuation_context import fence

        await fence(backend.db)
        profile = await update_project(
            product_id,
            project_id,
            ProjectPatch(configuration=initial["project_configuration"]),
            Response(),
            idempotency_key=step_key(plan, "profile"),
            expected_revision=workflow["source"]["profile_revision"],
            db=backend.db,
            actor=backend.actor,
        )
        await journal.once("profile", {"revision": profile["revision"]})
    configuration = await refresh_configuration(backend, product_id, project_id, initial, plan, journal)
    _, current = await backend.current(product_id, project_id, "security")
    if (current.revision, current.hash) != (configuration["revision"], configuration["hash"]):
        raise conflict("remediation_configuration_changed", "The Security configuration changed; the scan was not started.")
    readiness = await ensure_ready(backend, product_id, project_id, plan, journal)
    if readiness is not True:
        return {**receipt, **readiness}
    await new_consent(backend, product_id, project_id, plan, journal)
    run_input = await journal.once(
        "run_input",
        {
            "service_id": "security",
            "configuration_revision": configuration["revision"],
            "binding_id": plan["binding_id"],
            "capability": "vulnerability_remediation",
            "sources": [plan["source_ref"]],
        },
    )
    run = await retained_run(backend, product_id, project_id, plan, run_input)
    if run is None:
        # Ordinary admission captures the exact files, checks fresh connection,
        # source, grant, native qualification and budget policy, then queues once.
        from src.l5_continuation_context import fence

        await fence(backend.db)
        run = await backend.submit(product_id, project_id, "security", run_input, plan["idempotency_key"])
    await journal.once("run", {"run_id": run.run_id})
    current = await backend.result_store(product_id, project_id, "security")
    return await inspect(current, result_id, artifact_id, candidate_run_id=run.run_id, **selector)
