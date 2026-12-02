"""Explicit, single CI-repair successor; original publication history is retained."""

from copy import deepcopy
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from l5_services.continuum_attempts import children, conflict, digest, retry_material, validate_chain
from l5_services.continuum_task_board import board_plan
from l5_services.continuum_review_context import encoded
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt


def instructions(request):
    if "publication_repair" not in request.get("inputs", {}):
        return
    request["instructions"] += (
        " This is the single bounded CI correction of an existing pull/merge request, using the retained repaired tree. "
        "Read the retained CI evidence and owner diagnosis. Reproduce the failing repository CI commands locally; correct only the failing repair or its regression tests. "
        "Do not drop findings, weaken assertions, modify CI configuration, or restart the original assessment. "
        "The ordinary publication tool is bound by the host to append the newly validated tree to the SAME existing request. "
        "It cannot open another request. Run every original enrolled check after any edit. Preserve existing delivery and rescan choices."
    )


async def prepare(store, result_id, artifact_id, body, idempotency_key, *, _reconciled=False):
    from l5_services.security_remediation import public_receipt, selection

    if (set(body) != {"expected_predecessor_task_id", "expected_head_revision", "reason"}
        or not isinstance(body.get("expected_predecessor_task_id"), str)
        or not re.fullmatch(r"tsk_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", body["expected_predecessor_task_id"])
        or not isinstance(body.get("expected_head_revision"), str) or not re.fullmatch(r"[a-f0-9]{40}", body["expected_head_revision"])
        or not isinstance(body.get("reason"), str) or not 1 <= len(body["reason"].strip()) <= 1000
        or not isinstance(idempotency_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", idempotency_key)):
        raise HTTPException(422, detail={"code": "validation_error"})
    _, run, _ = await selection(store, result_id, artifact_id)
    key = (run.tenant_id, result_id, artifact_id)
    root = await store.session.get(SecurityRemediation, key, with_for_update=True, populate_existing=True)
    if root is None or root.actor_id != store.actor_id:
        raise HTTPException(404, detail={"code": "not_found"})
    rows = await children(store.session, key)
    validate_chain(root, rows, store.actor_id)
    for row in rows:
        if row.idempotency_key == idempotency_key:
            if row.request_digest != digest(body) or row.receipt.get("attempt_kind") != "ci_repair":
                raise conflict("idempotency_conflict")
            return public_receipt(row.receipt)
    if len(rows) >= 31 or any(row.receipt.get("attempt_kind") == "ci_repair" for row in rows):
        raise conflict("remediation_ci_repair_limit")
    parent = rows[-1] if rows else root
    saved = parent.receipt
    publication = saved.get("publication") or {}
    if (saved.get("task_id") != body["expected_predecessor_task_id"] or publication.get("head_revision") != body["expected_head_revision"]
        or (saved.get("task_observation") or {}).get("state") != "completed"):
        raise conflict("remediation_predecessor_changed")
    if (saved.get("auto_rescan") is not False or saved.get("publication_amendment") or saved.get("publication_phase")
        or any(saved.get(k) is not None for k in ("rescan_plan", "rescan_workflow", "candidate_run_id", "candidate_result_id"))
        or (saved.get("merge_workflow") or {}).get("attempted") or (saved.get("merge") or {}).get("state") in {"merged", "outcome_unknown", "queued"}):
        raise conflict("remediation_effect_reconciliation_required")
    reader = getattr(store, "security_remediation_ci_repair", None)
    if not callable(reader):
        raise conflict("remediation_ci_repair_unavailable")
    proof = await reader(run, saved)
    if proof["publication"]["provider_head"] != body["expected_head_revision"]:
        raise conflict("remediation_publication_changed")
    stopper = getattr(store, "security_remediation_stop_ci_observer", None)
    if not callable(stopper):
        raise conflict("remediation_ci_repair_unavailable")
    await stopper(run, saved)
    attempt_id = str(uuid4())
    target = {"schema": "task-ci-repair-target/v1", "source_task_id": saved["task_id"], "attempt_id": attempt_id,
              "result_id": result_id, "artifact_id": artifact_id,
              **{key: deepcopy(proof[key]) for key in ("publication", "source_completion_sha256", "repository_sha256")}}
    from l5_services.continuum_replan import coverage
    coverage(run, saved)
    request, patches, context = retry_material(saved)
    request["inputs"]["publication_repair"] = {"attempt_id": attempt_id}
    request["inputs"]["continuum_remediation"]["recovery_note"] = body["reason"].strip()
    instructions(request)
    checkpoint = proof["checkpoint"]
    request, documents, parts, raw, request_hash = board_plan(request, patches, context, checkpoint=checkpoint)
    if not documents or len(encoded(request)) > 30000:
        raise conflict("remediation_delivery_limit_exceeded")
    receipt = {
        "state": "awaiting_artifacts", "attempt_kind": "ci_repair", "publication_target": target,
        "task_request": request, "task_board_enabled": True, "task_board_request_sha256": request_hash,
        "idempotency_key": str(uuid5(NAMESPACE_URL, "continuum-ci-repair:" + ":".join((*key, attempt_id)))),
        "fixed": False, "review_constraints": deepcopy(context["owner_constraints"]),
        "patch_artifact_ids": sorted(patch["artifact_id"] for patch in patches),
        "patch_upload": {"patch": raw.decode(), "parts": parts, "content_type": "application/json"},
        "auto_rescan": False, "delivery_mode": saved["delivery_mode"], "attempt_id": attempt_id,
        "attempt_number": len(rows) + 2, "predecessor_task_id": saved["task_id"], "retained_checkpoint": checkpoint,
    }
    store.session.add(SecurityRemediationAttempt(
        tenant_id=key[0], result_id=key[1], artifact_id=key[2], attempt_id=attempt_id, attempt_number=len(rows) + 2,
        actor_id=store.actor_id, predecessor_task_id=saved["task_id"], predecessor_attempt_id=rows[-1].attempt_id if rows else None,
        idempotency_key=idempotency_key, request_digest=digest(body), root_digest=digest(root.receipt),
        predecessor_digest=digest(parent.receipt), reason=body["reason"], eligibility=proof["proof"], receipt=receipt,
        created_at=store.clock(), updated_at=store.clock()))
    try:
        await store.session.commit()
    except IntegrityError:
        await store.session.rollback()
        if _reconciled:
            raise conflict("remediation_attempt_conflict") from None
        return await prepare(store, result_id, artifact_id, body, idempotency_key, _reconciled=True)
    return public_receipt(receipt)
