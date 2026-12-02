"""Owner-selected pre-admission correction, fenced against delayed Task ingress."""

import re
from copy import deepcopy

from fastapi import HTTPException
from l5_services.continuum_attempts import children, conflict, digest
from l5_services.continuum_prepared_intent import replacement
from l5_services.continuum_review_context import review_constraints
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.security_remediation import public_receipt, selection
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_completion_service import required_acceptance
from src.agentauth.task_repository_policy import repositories
from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore
from src.auth.l5_owner_delegation import _owner
from src.l5_security_remediation import source_repository
from src.products.models import ProductOperation
from src.tasks.prepared_intent import AcceptedRequestError, retire
from src.tasks.records import payload_digest
from src.tasks.store import TaskStore, TaskStoreError

PREPARED_FIELDS = {
    "state",
    "task_request",
    "idempotency_key",
    "fixed",
    "auto_rescan",
    "delivery_mode",
    "review_constraints",
    "patch_artifact_ids",
    "patch_upload",
    "task_board_enabled",
    "task_board_request_sha256",
    "evidence_artifact_ids",
    "board_upload",
}


def validate(body, key):
    fields = {"expected_receipt_sha256", "expected_task_request_sha256", "reason", "auto_rescan", "delivery_mode", "review_constraints"}
    if (
        set(body) != fields
        or not isinstance(key, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key) is None
        or any(
            not isinstance(body[field], str) or re.fullmatch(r"[a-f0-9]{64}", body[field]) is None
            for field in ("expected_receipt_sha256", "expected_task_request_sha256")
        )
        or not isinstance(body["reason"], str)
        or not 1 <= len(body["reason"].strip()) <= 1000
        or len(body["reason"]) > 1000
        or type(body["auto_rescan"]) is not bool
        or not isinstance(body["delivery_mode"], str)
        or body["delivery_mode"] not in {"pull_request", "auto_merge"}
    ):
        raise HTTPException(422, detail={"code": "validation_error"})
    review_constraints(body)


async def preview(backend, product_id, project_id, result_id, artifact_id):
    store = await backend.result_store(product_id, project_id, "security", remediation_read_only=True)
    _, run, _ = await selection(store, result_id, artifact_id)
    row = await backend.db.get(SecurityRemediation, (run.tenant_id, result_id, artifact_id), populate_existing=True)
    if row is None or row.actor_id != store.actor_id or backend.actor.account_type != "human" or backend.actor.user_id != store.actor_id:
        raise HTTPException(404, detail={"code": "not_found"})
    return {
        "expected_receipt_sha256": digest(row.receipt),
        "expected_task_request_sha256": payload_digest(row.receipt["task_request"]),
        "idempotency_key": row.receipt["idempotency_key"],
        "state": row.receipt["state"],
        "auto_rescan": row.receipt["auto_rescan"],
        "delivery_mode": row.receipt["delivery_mode"],
        "review_constraints": deepcopy(row.receipt.get("review_constraints", [])),
        "revision": (row.receipt.get("prepared_intent") or {}).get("revision", 1),
        "correction_state": "complete" if row.receipt.get("prepared_intent") else (row.receipt.get("prepared_intent_correction") or {}).get("state"),
    }


async def authorize(backend, run, request, delivery, *, policies=None, repository_reader=None):
    configuration, _ = await _owner(backend, run.product_id, run.project_id, "security")
    if configuration.configuration_id != run.configuration_id:
        raise HTTPException(404, detail={"code": "not_found"})
    expected = await (repository_reader or source_repository)(backend.db, backend.actor, run)
    try:
        policy = await run_in_threadpool(
            (policies or TaskServicePolicyStore()).get,
            tenant_id=run.tenant_id,
            canonical_principal_id="human:" + backend.actor.user_id,
        )
        if (
            not policy
            or policy.get("status") != "active"
            or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
            or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
        ):
            raise ValueError()
        binding = repositories(policy).get(request["inputs"]["repository_binding"]) or {}
        if binding.get("continuum_branch_source"):
            from src.agentauth.task_repository_policy import freeze_continuum_source
            from src.l5_continuum_task_source import run_target

            target = await run_target(backend.db, backend.actor, run)
            binding = freeze_continuum_source(
                {"alias": request["inputs"]["repository_binding"], "binding": binding}, {"target": target, "repository": expected}
            )["binding"]
        if (
            any(binding.get(key) != value for key, value in expected.items())
            or binding.get("source_revision") != run.input["sources"][0]["record_revision"]
            or delivery == "auto_merge"
            and binding.get("remediation_auto_merge") is not True
        ):
            raise ValueError()
        required_acceptance(binding, request["acceptance_criteria"])
    except (ValueError, TypeError, KeyError, TaskStoreError, TaskServicePolicyError):
        raise conflict("remediation_prepared_policy_unconfirmed") from None
    # An absent Task pointer cannot hide a previously journaled controller.
    job = await backend.db.scalar(
        select(ProductOperation.id)
        .where(
            ProductOperation.tenant_id == run.tenant_id,
            ProductOperation.request["result_id"].as_string() == request["inputs"]["continuum_remediation"]["result_id"],
            ProductOperation.request["artifact_id"].as_string() == request["inputs"]["continuum_remediation"]["artifact_id"],
        )
        .limit(1)
    )
    if job is not None:
        raise conflict("remediation_prepared_effect_exists")


async def start(backend, product_id, project_id, result_id, artifact_id, body, idempotency_key, *, repository=None, authority=None):
    validate(body, idempotency_key)
    store = await backend.result_store(product_id, project_id, "security")
    _, run, _ = await selection(store, result_id, artifact_id)
    if backend.actor.account_type != "human" or backend.actor.user_id != store.actor_id:
        raise HTTPException(404, detail={"code": "not_found"})
    key = (run.tenant_id, result_id, artifact_id)
    request_hash = digest(body)
    authority = authority or authorize

    async def locked():
        row = await backend.db.get(SecurityRemediation, key, with_for_update=True, populate_existing=True)
        if row is None or row.actor_id != store.actor_id:
            raise HTTPException(404, detail={"code": "not_found"})
        return row

    row = await locked()
    completed = row.receipt.get("prepared_intent")
    if completed:
        if completed["operation_key"] != idempotency_key or completed["request_digest"] != request_hash:
            raise conflict("remediation_prepared_intent_changed")
        return public_receipt(row.receipt)
    pending = row.receipt.get("prepared_intent_correction")
    if pending:
        if pending["operation_key"] != idempotency_key or pending["request_digest"] != request_hash:
            raise conflict("remediation_prepared_intent_changed")
        if pending["state"] != "pending":
            raise conflict("remediation_task_already_admitted")
    else:
        original = deepcopy(row.receipt)
        payload = original.get("task_request", {}).get("inputs", {}).get("continuum_remediation", {})
        if (
            digest(original) != body["expected_receipt_sha256"]
            or payload_digest(original.get("task_request")) != body["expected_task_request_sha256"]
        ):
            raise conflict("remediation_prepared_intent_changed")
        if (
            set(original) - PREPARED_FIELDS
            or original.get("state") not in {"reviewed", "awaiting_artifacts", "awaiting_board"}
            or original.get("fixed") is not False
            or await children(backend.db, key)
        ):
            raise conflict("remediation_prepared_effect_exists")
        request = original["task_request"]
        if (
            payload.get("source_ref") != run.input["sources"][0]
            or payload.get("result_id") != result_id
            or payload.get("artifact_id") != artifact_id
            or request.get("product_id") != run.product_id
            or request.get("project_id") != run.project_id
            or request.get("persona") != "agent-task-gpt-developer"
        ):
            raise conflict("remediation_original_evidence_unconfirmed")
        updated = replacement(original, body, idempotency_key)
        await authority(backend, run, updated["task_request"], body["delivery_mode"])
        pending = {"state": "pending", "operation_key": idempotency_key, "request_digest": request_hash, "replacement": updated}
        row.receipt = {**original, "prepared_intent_correction": pending}
        row.updated_at = store.clock()
        # After this commit all ordinary repair writes refuse until the guard
        # is resolved. A crash cannot silently restore the old producer intent.
        await backend.db.commit()

    row = await locked()
    completed = row.receipt.get("prepared_intent")
    if completed:
        if completed["operation_key"] != idempotency_key or completed["request_digest"] != request_hash:
            raise conflict("remediation_prepared_intent_changed")
        return public_receipt(row.receipt)
    if row.receipt.get("prepared_intent_correction") != pending:
        raise conflict("remediation_prepared_intent_changed")
    updated = deepcopy(pending["replacement"])
    original = updated["prepared_intent"]["original_receipt"]
    if {name: value for name, value in row.receipt.items() if name != "prepared_intent_correction"} != original:
        raise conflict("remediation_prepared_intent_changed")
    await authority(backend, run, updated["task_request"], body["delivery_mode"])
    try:
        proof = await run_in_threadpool(
            retire,
            repository or TaskStore(),
            tenant=run.tenant_id,
            principal="human:" + store.actor_id,
            idempotency_key=original["idempotency_key"],
            request_digest=body["expected_task_request_sha256"],
            replacement_key=updated["idempotency_key"],
            correction_digest=request_hash,
        )
    except AcceptedRequestError:
        row.receipt = {**original, "prepared_intent_correction": {**pending, "state": "refused"}}
        row.updated_at = store.clock()
        await backend.db.commit()
        raise conflict("remediation_task_already_admitted") from None
    except TaskStoreError:
        raise HTTPException(503, detail={"code": "remediation_prepared_guard_unconfirmed"}) from None
    await authority(backend, run, updated["task_request"], body["delivery_mode"])
    updated["prepared_intent"]["supersession_guard"] = proof
    row.receipt, row.updated_at = updated, store.clock()
    await backend.db.commit()
    return public_receipt(updated)
