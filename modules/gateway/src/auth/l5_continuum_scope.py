"""One proven Continuum candidate may differ from the unchanged Product pin.

The parent retains ordinary configured sources. This distinct consent authorizes
only one child with the retained root scan key. Every boundary resolves the
server-owned plan and original binding again; a supplied SHA is never authority.
No provider I/O, commit, source mutation or legacy grant fallback exists here.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256

from fastapi import HTTPException
from l5_services.continuum_attempts import resolve_row
from l5_services.continuum_verification import ContinuumVerification
from l5_services.models.run import Run
from l5_services.security_remediation import expected_exclusions
from l5_services.well_architected_sources import canonical_source

from src.l5_service_identity import worker_id
from src.products.models import ProductSourceBinding, Project

CONSENT = "continuum_verification"
OCCURRENCE = "continuum_verification_occurrence"
MODE = "detached_candidate_v1"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def denied():
    return HTTPException(409, detail={"code": "continuum_verification_scope_changed"})


def selector(result_id, artifact_id, attempt_id, plan):
    return ContinuumVerification(result_id=result_id, artifact_id=artifact_id, attempt_id=attempt_id, plan_sha256=digest(plan)).model_dump(
        exclude_none=True
    )


def parent_source(consent):
    return consent.get("product_source_ref", consent.get("original_source_ref"))


def selection(initial, plan, original, ref):
    return {
        "schema_version": "1.0",
        "selector": deepcopy(ref),
        "plan": deepcopy(plan),
        "original_source_ref": deepcopy(original),
        **(
            {
                "product_source_ref": deepcopy(initial["continuum_target"]["original_source_ref"]),
                "continuum_target": {"target_id": initial["continuum_target"]["target_id"], "target_sha256": digest(initial["continuum_target"])},
            }
            if initial.get("continuum_target")
            else {}
        ),
        "source_binding_id": initial["source_binding_id"],
        "source_binding_generation": initial["source_binding_generation"],
        "configuration_id": initial["configuration_id"],
        "configuration_revision": initial["configuration_revision"],
        "configuration_hash": initial["configuration_hash"],
        "exclusions": deepcopy(plan.get("rescan_coverage", {}).get("exclusions", initial["desired_settings"].get("exclusions", []))),
    }


def occurrence_source(grant):
    scope = grant.execution_scope
    consent = scope.get(CONSENT) if isinstance(scope, dict) else None
    proof = scope.get(OCCURRENCE) if isinstance(scope, dict) else None
    if (
        grant.service_id != worker_id("security")
        or not grant.parent_delegation_id
        or grant.capabilities != ["vulnerability_remediation"]
        or not isinstance(consent, dict)
        or not isinstance(proof, dict)
        or set(proof) != {"selection_sha256", "parent_delegation_id", "idempotency_key"}
        or proof["parent_delegation_id"] != grant.parent_delegation_id
        or proof["selection_sha256"] != digest(consent)
        or proof["idempotency_key"] != consent.get("plan", {}).get("idempotency_key")
    ):
        return None
    source = consent.get("plan", {}).get("source_ref")
    original = consent.get("original_source_ref")
    if (
        not isinstance(source, dict)
        or not isinstance(original, dict)
        or source == original
        or source.get("record_type") != "repository_commit"
        or not re.fullmatch(r"[a-f0-9]{40}", source.get("record_revision", ""))
        or set(source) != set(original)
        or any(source[k] != original[k] for k in original if k != "record_revision")
        or source.get("tenant_id") != grant.tenant_id
        or source.get("project_id") != grant.project_id
        or len(grant.sources or []) != 2
        or source not in grant.sources
    ):
        return None
    return source


def occurrence_binding(grant, binding):
    source = occurrence_source(grant)
    consent = (grant.execution_scope or {}).get(CONSENT, {})
    original = parent_source(consent) or {}
    revision = (binding.observed or {}).get("source_revision") or (binding.desired or {}).get("source_revision")
    return bool(
        source
        and binding.kind == "repository"
        and binding.provider == "github"
        and binding.id == consent.get("source_binding_id")
        and binding.generation == consent.get("source_binding_generation")
        and binding.tenant_id == grant.tenant_id
        and binding.project_id == grant.project_id
        and binding.installation_id == source["source_connection_id"]
        and binding.native_id == source["record_id"]
        and revision == original.get("record_revision")
        and binding.unlinked_at is None
        and binding.status in {"healthy", "degraded"}
    )


def parent_scope(scope):
    return {k: v for k, v in scope.items() if k != OCCURRENCE} if isinstance(scope, dict) else scope


def matches_run(grant, run):
    """Retained Run input/admission must match this exact candidate child."""
    verification = (grant.execution_scope or {}).get(CONSENT)
    if verification is None and run.input.get(CONSENT) is None and (run.admission or {}).get(CONSENT) is None:
        return True
    return bool(
        verification
        and occurrence_source(grant) is not None
        and run.input.get(CONSENT) == verification.get("selector")
        and (run.admission or {}).get(CONSENT) == verification
        and run.input.get("sources") == [verification.get("plan", {}).get("source_ref")]
        and (run.admission or {}).get("exclusions") == verification.get("exclusions")
    )


async def lock_receipt(db, *, tenant_id, owner_id, ref):
    """Lock only the intent, before the ordinary Product/source lock order."""
    try:
        parsed = ContinuumVerification.model_validate(ref)
        await resolve_row(db, (tenant_id, parsed.result_id, parsed.artifact_id), owner_id, attempt_id=parsed.attempt_id, write=True)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise denied() from None


async def resolve(db, *, tenant_id, product_id, project_id, owner_id, ref, lock=False):
    try:
        ref = ContinuumVerification.model_validate(ref).model_dump(exclude_none=True)
        _, row, rows = await resolve_row(
            db, (tenant_id, ref["result_id"], ref["artifact_id"]), owner_id, attempt_id=ref.get("attempt_id"), write=lock
        )
        if rows and row is not rows[-1]:
            raise denied()
        receipt = row.receipt
        workflow = receipt.get("rescan_workflow") or {}
        plan = receipt.get("rescan_plan") or {}
        initial = workflow.get("initial") or {}
        consent = initial.get(CONSENT)
        observed = receipt.get("task_observation") or {}
        original = await db.get(Run, (tenant_id, plan.get("source_run_id")), populate_existing=True)
        if (
            workflow.get("mode") != MODE
            or not isinstance(consent, dict)
            or ref != consent.get("selector")
            or digest(plan) != ref["plan_sha256"]
            or initial.get("plan_sha256") != digest(plan)
            or consent.get("plan") != plan
            or receipt.get("auto_rescan") is not True
            or original is None
            or (original.product_id, original.project_id, original.service_id) != (product_id, project_id, "security")
            or original.admission.get("scope", {}).get("owner_id") != owner_id
            or original.input.get("capability") != "vulnerability_remediation"
            or len(original.input.get("sources", [])) != 1
            or original.configuration_id != consent.get("configuration_id")
            or original.input["sources"][0] != consent.get("original_source_ref")
            or plan.get("max_scans") != 1
            or plan.get("source_result_id") != ref["result_id"]
            or plan.get("artifact_id") != ref["artifact_id"]
            or plan.get("task_id") != receipt.get("task_id")
            or observed.get("validated_commit") != plan.get("source_ref", {}).get("record_revision")
            or receipt.get("publication") != plan.get("publication")
            or plan.get("publication", {}).get("head_revision") != observed.get("validated_commit")
            or consent.get("exclusions") != expected_exclusions(original, receipt)
        ):
            raise denied()
        if observed.get("state") != "completed" or not observed.get("completion_receipt"):
            from src.l5_security_publication import completed_evidence

            if not await completed_evidence(
                db,
                tenant_id=tenant_id,
                owner_id=owner_id,
                run=original,
                receipt=receipt,
                result_id=ref["result_id"],
                artifact_id=ref["artifact_id"],
                attempt_id=ref.get("attempt_id"),
            ):
                raise denied()
        source = await db.get(ProductSourceBinding, (tenant_id, consent["source_binding_id"]), with_for_update=lock, populate_existing=True)
        project = await db.get(Project, (tenant_id, project_id), populate_existing=True)
        expected = parent_source(consent)
        if consent.get("continuum_target") is not None:
            from src.auth import l5_continuum_branch_scope as branch

            target = await branch.resolve(
                db, tenant_id=tenant_id, product_id=product_id, project_id=project_id, owner_id=owner_id, ref=consent["continuum_target"]
            )
            if (
                original.input.get(branch.TARGET) != consent["continuum_target"]
                or original.admission.get(branch.TARGET) != target
                or target["source_ref"] != consent["original_source_ref"]
                or target["original_source_ref"] != expected
            ):
                raise denied()
        elif "product_source_ref" in consent or original.input.get("continuum_target") is not None:
            raise denied()
        if (
            source is None
            or source.tenant_id != tenant_id
            or source.project_id != project_id
            or source.kind != "repository"
            or source.provider != "github"
            or source.unlinked_at is not None
            or source.status not in {"healthy", "degraded"}
            or source.generation != consent["source_binding_generation"]
            or source.installation_id != expected["source_connection_id"]
            or source.native_id != expected["record_id"]
            or ((source.observed or {}).get("source_revision") or (source.desired or {}).get("source_revision")) != expected["record_revision"]
            or project is None
            or project.archived_at is not None
            or sum(canonical_source(item) == expected for item in ((project.configuration or {}).get("basic", {}).get("repositories") or [])) != 1
        ):
            raise denied()
        return deepcopy(consent)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise denied() from None


async def current(db, grant):
    scope = grant.execution_scope
    if not isinstance(scope, dict) or CONSENT not in scope or grant.service_id != worker_id("security"):
        return False
    consent = scope[CONSENT]
    try:
        if (
            not isinstance(consent, dict)
            or any(consent.get(k) != scope.get(k) for k in ("configuration_id", "configuration_revision", "configuration_hash"))
            or parent_source(consent) not in scope.get("sources", [])
            or scope.get("binding_id") != consent.get("plan", {}).get("binding_id")
        ):
            return False
        expected = await resolve(
            db,
            tenant_id=grant.tenant_id,
            product_id=grant.product_id,
            project_id=grant.project_id,
            owner_id=grant.created_by,
            ref=consent["selector"],
        )
        return expected == consent and (OCCURRENCE not in scope or occurrence_source(grant) is not None)
    except (HTTPException, KeyError, TypeError, ValueError):
        return False


def proof(consent, parent_id, idempotency_key):
    if idempotency_key != consent["plan"]["idempotency_key"]:
        raise denied()
    return {"selection_sha256": digest(consent), "parent_delegation_id": parent_id, "idempotency_key": idempotency_key}
