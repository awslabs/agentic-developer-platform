"""Explicit owner replacement of an unused pending scan's authorization.

Preview is read-only. Acceptance only appends an epoch. The original controller
uses ordinary grant revocation, authorization and binding checks to advance it.
An accepted epoch without a provable native grant cannot be renewed again, even
after expiry: recovery never infers authority or rolls its absolute expiry.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from l5_services.api.bindings import _intent_hash
from l5_services.continuum_attempts import resolve_row
from l5_services.continuum_authority import base_digest, control_key, digest, effective_workflow, epochs, public_epoch
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.preparation import AdmissionPreparation
from l5_services.models.receipt import RunReceipt
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.auth import l5_continuum_scope as continuum
from src.auth import l5_owner_delegation as native
from src.l5_continuation_context import OPERATION, SCHEMA, aware, intent
from src.l5_security_remediation_readiness import check_request, identity, require_consent_window, selected, validate_pin
from src.l5_security_remediation_rescan import check_idle
from src.products.models import Product, ProductOperation, Project
from src.shared.models.audit import AuditLog
from src.shared.models.vault import CredentialServiceDelegation as Grant

MARGIN_SECONDS = 900


class RenewalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: AwareDatetime


def fail(code="remediation_authorization_changed", status=409):
    raise HTTPException(status, detail={"code": code})


class Snapshot:
    """Read a fixed journal without committing the caller's admission fences."""

    def __init__(self, workflow):
        self.workflow = workflow

    async def read(self):
        return deepcopy(self.workflow)


async def resolve(backend, product_id, project_id, result_id, artifact_id, attempt_id, *, write=False):
    _, row, children = await resolve_row(
        backend.db, (backend.actor.org_id, result_id, artifact_id), backend.actor.user_id, attempt_id=attempt_id, write=write
    )
    if children and row is not children[-1]:
        fail("remediation_attempt_superseded")
    configuration, _ = await native._owner(backend, product_id, project_id, "security")
    initial = (row.receipt.get("rescan_workflow") or {}).get("initial") or {}
    if initial.get("configuration_id") != configuration.configuration_id:
        fail("not_found", 404)
    return row


async def controller(backend, product_id, project_id, row, attempt_id, *, write=False, worker=False):
    pointer = row.receipt.get("continuation") or {}
    if pointer.get("schema") != SCHEMA or pointer.get("mode") != "server":
        fail("remediation_continuation_required")
    if write:
        # Same order as continuation.fence: root, Product, Project, operation.
        for model, identifier in ((Product, product_id), (Project, project_id)):
            if await backend.db.get(model, (backend.actor.org_id, identifier), with_for_update=True, populate_existing=True) is None:
                fail()
    job = await backend.db.get(ProductOperation, (backend.actor.org_id, pointer.get("operation_id")), with_for_update=write, populate_existing=True)
    if (
        job is None
        or job.operation != OPERATION
        or job.request_hash != digest(job.request)
        or (job.actor_id, job.product_id, job.project_id) != (backend.actor.user_id, product_id, project_id)
    ):
        fail("remediation_continuation_changed")
    expected = {
        "result_id": row.result_id,
        "artifact_id": row.artifact_id,
        "attempt_id": attempt_id,
        "product_id": product_id,
        "project_id": project_id,
        "run_id": row.receipt["rescan_plan"]["source_run_id"],
        "configuration_id": row.receipt["rescan_workflow"]["initial"]["configuration_id"],
        "intent_sha256": digest(intent(row.receipt)),
        "publication_operation_id": (row.receipt.get("publication_phase") or {}).get("operation_id"),
        "publication_ref_recovery_operation_id": (row.receipt.get("publication_ref_recovery") or {}).get("operation_id"),
    }
    if any(job.request.get(k) != v for k, v in expected.items()):
        fail("remediation_continuation_changed")
    now = datetime.now(UTC)
    if aware(job.expires_at) <= now or job.state not in {"waiting", "unknown", "running"}:
        fail("remediation_continuation_expired")
    if not worker and job.state == "running" and job.lease_until and aware(job.lease_until) > now:
        fail("remediation_continuation_busy")
    return job


async def unused(backend, product_id, project_id, original, plan, workflow, grant):
    """Refuse all admission preparation, captures, child grants and shared use."""
    db, tenant = backend.db, backend.actor.org_id
    await check_idle(backend, product_id, project_id, original)
    key = (tenant, product_id, project_id, "security", backend.actor.user_id, "submit", plan["idempotency_key"])
    if (
        await db.get(RunReceipt, key, populate_existing=True) is not None
        or await db.get(AdmissionPreparation, key, populate_existing=True) is not None
    ):
        fail("remediation_scan_already_prepared")
    child = await db.scalar(select(Grant.id).where(Grant.parent_delegation_id == grant.id).limit(1))
    if child is not None:
        fail("remediation_authority_shared")
    captures = await db.scalar(
        select(ProductOperation.id)
        .where(
            ProductOperation.tenant_id == tenant,
            ProductOperation.operation == "captureL5Source",
            ProductOperation.request["admission_key"].as_string() == plan["idempotency_key"],
        )
        .limit(1)
    )
    if captures is not None:
        fail("remediation_scan_already_prepared")
    others = await db.scalar(
        native._query(backend, product_id, project_id, "security")
        .where(
            Grant.id != grant.id,
            Grant.revoked_at.is_(None),
            Grant.expires_at > datetime.now(UTC),
            Grant.operation_id.is_(None),
        )
        .limit(1)
    )
    if others is not None:
        fail("remediation_authority_shared")
    uses = (
        await db.scalars(
            select(SetupIntent)
            .where(
                SetupIntent.tenant_id == tenant,
                SetupIntent.authorization["delegation_id"].as_string() == grant.id,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    saved, pin = workflow.get("readiness_operation"), workflow.get("readiness_input")
    if len(uses) != int(saved is not None):
        fail("remediation_authority_shared")
    for use in uses:
        operation = await db.get(BindingOperation, (tenant, use.operation_id), populate_existing=True)
        if (
            pin is None
            or use.operation_id != saved.get("operation_id")
            or use.intent_hash != _intent_hash(use)
            or use.request != pin["request"]
            or use.scope != pin["scope"]
            or use.configuration_id != original.configuration_id
            or use.binding_generation != pin["next_generation"]
            or use.idempotency_key != pin["idempotency_key"]
            or (use.product_id, use.project_id, use.service_id, use.actor_id) != (product_id, project_id, "security", backend.actor.user_id)
            or operation is None
            or operation.state != "succeeded"
            or operation.action != "check"
            or operation.binding_id != plan["binding_id"]
        ):
            fail("remediation_authority_shared")
        unsettled = await db.scalar(
            select(SetupWork.work_id)
            .where(
                SetupWork.tenant_id == tenant,
                SetupWork.operation_id == use.operation_id,
                SetupWork.completed_at.is_(None),
            )
            .limit(1)
        )
        if unsettled is not None:
            fail("remediation_authority_busy")
    # A run may have used the parent directly, without a derived child.
    from l5_services.models.run import Run

    if (
        await db.scalar(
            select(Run.run_id)
            .where(
                Run.tenant_id == tenant,
                Run.admission["delegation_id"].as_string() == grant.id,
            )
            .limit(1)
        )
        is not None
    ):
        fail("remediation_authority_shared")


async def prior_grant(backend, product_id, project_id, plan, workflow, *, write=False, recovery=None):
    # An authorize response can be lost after its native grant/audit commit.
    # Retained input plus the deterministic ID and exact native audit prove that
    # grant without inventing a journal receipt or replaying expired authority.
    name = "readiness_delegation" if workflow.get("readiness_delegation_input") else "delegation"
    saved, request = workflow.get(name) or {}, workflow.get(name + "_input") or {}
    step = "readiness-delegation" if name == "readiness_delegation" else "delegation"
    key = control_key(plan, step, workflow)
    grant_id = str(
        uuid5(
            NAMESPACE_URL,
            "adp:l5-owner-delegation:"
            + native._digest(
                [
                    backend.actor.org_id,
                    product_id,
                    project_id,
                    "security",
                    backend.actor.user_id,
                    key,
                ]
            ),
        )
    )
    if workflow.get("delegation") and workflow["delegation"]["delegation_id"] != grant_id:
        fail("remediation_authority_shared")
    query = native._query(backend, product_id, project_id, "security").where(Grant.id == grant_id)
    grant = await backend.db.scalar(query.with_for_update() if write else query)
    if (
        grant is None
        or saved
        and saved.get("delegation_id") != grant_id
        or grant.parent_delegation_id is not None
        or grant.operation_id is not None
        or grant.attempt_id is not None
        or grant.lease_fence is not None
        or not grant.execution_scope
        or saved
        and request.get("expires_at") != saved.get("expires_at")
        or aware(grant.expires_at).isoformat() != request.get("expires_at")
        or native._digest(grant.execution_scope) != request.get("scope_digest")
        or request.get("binding_id") != plan["binding_id"]
        or request.get(continuum.CONSENT) != (grant.execution_scope.get(continuum.CONSENT) or {}).get("selector")
    ):
        fail("remediation_authority_unconfirmed")
    audit = (
        await backend.db.scalars(
            select(AuditLog).where(
                AuditLog.org_id == backend.actor.org_id,
                AuditLog.actor_id == backend.actor.user_id,
                AuditLog.event_type == "l5_service_authorized",
                AuditLog.details["delegation_id"].as_string() == grant.id,
            )
        )
    ).all()
    if len(audit) != 1 or audit[0].details.get("request_hash") != native._digest(
        {"scope": grant.execution_scope, "expires_at": request["expires_at"]}
    ):
        fail("remediation_authority_unconfirmed")
    view = native._view(grant)
    view.pop("active")
    if recovery is None:
        if grant.revoked_at is not None:
            fail("remediation_authority_changed")
    elif grant.revoked_at is not None:
        if grant.revision != recovery["revision"] + 1:
            fail("remediation_authority_changed")
        view.update(revision=recovery["revision"], revoked_at=None)
    return grant, view


async def scope(backend, product_id, project_id, row, attempt_id, *, write=False, worker=False, prior_count=None, recovery=None):
    raw = row.receipt.get("rescan_workflow") or {}
    workflow = effective_workflow(raw, count=prior_count)
    plan = row.receipt.get("rescan_plan") or {}
    if (
        workflow.get("mode") != continuum.MODE
        or row.receipt.get("auto_rescan") is not True
        or not plan
        or plan.get("max_scans") != 1
        or any(
            row.receipt.get(name) is not None for name in ("candidate_run_id", "candidate_result_id", "merge", "merge_workflow", "verified_revision")
        )
        or workflow.get("run") is not None
    ):
        fail("remediation_scan_already_prepared")
    job = await controller(backend, product_id, project_id, row, attempt_id, write=write, worker=worker)
    if write:
        await backend.db.get(
            Configuration, (backend.actor.org_id, workflow["initial"]["configuration_id"]), with_for_update=True, populate_existing=True
        )
        await backend.db.get(Binding, (backend.actor.org_id, plan["binding_id"]), with_for_update=True, populate_existing=True)
    configuration, version, binding, _ = await selected(backend, product_id, project_id, plan, Snapshot(workflow))
    if binding.state != "ready":
        fail("remediation_readiness_binding_busy")
    original = await backend.get_run(product_id, project_id, "security", plan["source_run_id"])
    grant, old = await prior_grant(backend, product_id, project_id, plan, workflow, write=write, recovery=recovery)
    await unused(backend, product_id, project_id, original, plan, workflow, grant)
    new = await native.delegation_scope(
        backend,
        product_id,
        project_id,
        "security",
        binding_id=binding.binding_id,
        for_control=True,
        continuum_verification=workflow["initial"][continuum.CONSENT]["selector"],
    )
    pending_check = workflow.get("readiness_input") if workflow.get("readiness_operation") is None else None
    expected_generation = binding.generation
    if pending_check is not None:
        validate_pin(pending_check, configuration, version, binding)
        if (
            pending_check["binding_generation"] != binding.generation
            or pending_check["next_generation"] != binding.generation + 1
            or pending_check["request"] != check_request(binding, version)
            or pending_check["if_match"] != f'"{binding.revision}"'
            or pending_check["idempotency_key"] != control_key(plan, "readiness-check", workflow)
        ):
            fail("remediation_authority_scope_changed")
        expected_generation = pending_check["next_generation"]
    old_scope = {**new["scope"], "binding_generation": grant.binding_generation}
    if (
        old_scope != grant.execution_scope
        or grant.binding_generation != expected_generation
        or any(
            getattr(grant, name) != grant.execution_scope.get(name)
            for name in ("operations", "sources", "capabilities", "visibility", "credential_id", "created_by", "binding_generation")
        )
    ):
        fail("remediation_authority_scope_changed")
    run_input = {
        "service_id": "security",
        "configuration_revision": version.revision,
        "binding_id": binding.binding_id,
        "capability": "vulnerability_remediation",
        "sources": [deepcopy(plan["source_ref"])],
        continuum.CONSENT: deepcopy(workflow["initial"][continuum.CONSENT]["selector"]),
    }
    if workflow.get("run_input") is not None and workflow["run_input"] != run_input:
        fail("remediation_scan_changed")
    value = {
        "schema_version": "1.0",
        "base_digest": base_digest(raw),
        "previous_request_hash": (workflow.get("authorization_epoch") or {}).get("request_hash"),
        "continuation": {"operation_id": job.id, "request_hash": job.request_hash, "expires_at": aware(job.expires_at).isoformat()},
        "scan_idempotency_key": plan["idempotency_key"],
        "plan_sha256": digest(plan),
        "run_input": run_input,
        "configuration": {"id": configuration.configuration_id, "revision": version.revision, "hash": version.hash},
        "retire_grant": old,
        "replacement_grant": new,
        "readiness_check": {
            "request": check_request(binding, version),
            "binding_revision": binding.revision,
            "binding_generation": binding.generation,
            "next_generation": binding.generation + 1,
            "identity": identity(binding),
            "scope": deepcopy(binding.scope),
        },
        "limits": deepcopy(version.settings["limits"]),
        "exclusions": deepcopy((plan.get("rescan_coverage") or {}).get("exclusions", version.settings.get("exclusions", []))),
    }
    return value, grant


def expiry_bounds(value):
    now = datetime.now(UTC)
    earliest = now + timedelta(seconds=value["limits"]["deadline_seconds"] + MARGIN_SECONDS)
    latest = min(now + timedelta(hours=24), datetime.fromisoformat(value["continuation"]["expires_at"]))
    if earliest >= latest:
        fail("remediation_authorization_window_unavailable")
    return earliest, latest


async def preview(backend, product_id, project_id, result_id, artifact_id, *, attempt_id=None):
    row = await resolve(backend, product_id, project_id, result_id, artifact_id, attempt_id)
    value, _ = await scope(backend, product_id, project_id, row, attempt_id)
    earliest, latest = expiry_bounds(value)
    return {
        "scope": value,
        "scope_digest": digest(value),
        "earliest_expires_at": earliest.isoformat(),
        "latest_expires_at": latest.isoformat(),
        "scan_deadline_seconds": value["limits"]["deadline_seconds"],
        "admission_margin_seconds": MARGIN_SECONDS,
    }


async def renew(backend, product_id, project_id, result_id, artifact_id, body, idempotency_key, if_match, *, attempt_id=None):
    if not idempotency_key or if_match is None:
        fail("precondition_required", 428)
    if (
        not isinstance(idempotency_key, str)
        or not 16 <= len(idempotency_key) <= 128
        or not all(c.isascii() and (c.isalnum() or c in "_-") for c in idempotency_key)
    ):
        fail("validation_error", 422)
    body = RenewalRequest.model_validate(body)
    row = await resolve(backend, product_id, project_id, result_id, artifact_id, attempt_id, write=True)
    raw = row.receipt["rescan_workflow"]
    saved = epochs(raw)
    for epoch in saved:
        if epoch["idempotency_key"] == idempotency_key:
            request = epoch["request"]
            if (
                request["scope_digest"] != body.scope_digest
                or request["expires_at"] != body.expires_at.astimezone(UTC).isoformat()
                or if_match != f'"{request["configuration_hash"]}"'
            ):
                fail("idempotency_conflict")
            await backend.db.commit()
            return public_epoch(epoch)
    if len(saved) >= 8:
        fail("remediation_authorization_limit")
    value, _ = await scope(backend, product_id, project_id, row, attempt_id, write=True)
    if if_match != f'"{value["configuration"]["hash"]}"' or body.scope_digest != digest(value):
        fail("remediation_authorization_scope_changed", 412)
    earliest, latest = expiry_bounds(value)
    if not earliest <= body.expires_at <= latest:
        fail("remediation_authorization_expiry_invalid", 422)
    request = {
        "scope": value,
        "scope_digest": body.scope_digest,
        "expires_at": body.expires_at.astimezone(UTC).isoformat(),
        "configuration_hash": value["configuration"]["hash"],
    }
    epoch = {
        "schema_version": "1.0",
        "sequence": len(saved) + 1,
        "idempotency_key": idempotency_key,
        "request": request,
        "request_hash": digest(request),
        "previous_request_hash": saved[-1]["request_hash"] if saved else None,
        "authorized_at": datetime.now(UTC).isoformat(),
        "workflow": {},
    }
    receipt = deepcopy(row.receipt)
    receipt["rescan_workflow"].setdefault("authorization_renewals", []).append(epoch)
    epochs(receipt["rescan_workflow"])
    row.receipt, row.updated_at = receipt, datetime.now(UTC)
    await backend.db.commit()
    return public_epoch(epoch)


async def retire(backend, product_id, project_id, journal):
    """Recover an ordinary CAS revocation under the same epoch, never restore it."""
    workflow = await journal.read()
    epoch = workflow.get("authorization_epoch")
    if epoch is None or workflow.get("renewal_retirement") is not None:
        return
    row = await journal.row()
    saved = epochs(row.receipt["rescan_workflow"])
    if saved[-1]["request_hash"] != epoch["request_hash"]:
        fail()
    expected = epoch["request"]["scope"]
    require_consent_window(epoch["request"], expected["limits"]["deadline_seconds"])
    value, grant = await scope(
        backend,
        product_id,
        project_id,
        row,
        journal.attempt_id,
        write=True,
        worker=True,
        prior_count=len(saved) - 1,
        recovery=expected["retire_grant"],
    )
    if value != expected:
        fail("remediation_authorization_scope_changed")
    if grant.revoked_at is None:
        await native.revoke_grant(
            backend,
            product_id,
            project_id,
            "security",
            grant.id,
            f'"{expected["retire_grant"]["revision"]}"',
            continuum_authorization=epoch["request_hash"],
        )
    audits = (
        await backend.db.scalars(
            select(AuditLog).where(
                AuditLog.org_id == backend.actor.org_id,
                AuditLog.actor_id == backend.actor.user_id,
                AuditLog.event_type == "l5_service_revoked",
                AuditLog.details["delegation_id"].as_string() == grant.id,
            )
        )
    ).all()
    if (
        len(audits) != 1
        or audits[0].details.get("continuum_authorization") != epoch["request_hash"]
        or grant.revoked_at is None
        or grant.revision != expected["retire_grant"]["revision"] + 1
        or aware(audits[0].created_at) < datetime.fromisoformat(epoch["authorized_at"])
        or aware(grant.revoked_at) < datetime.fromisoformat(epoch["authorized_at"])
    ):
        fail("remediation_authority_revocation_unconfirmed")
    await journal.once(
        "renewal_retirement",
        {
            "delegation_id": grant.id,
            "previous_revision": expected["retire_grant"]["revision"],
            "revision": grant.revision,
            "expires_at": aware(grant.expires_at).isoformat(),
            "revoked_at": aware(grant.revoked_at).isoformat(),
            "audit_id": audits[0].id,
        },
    )
