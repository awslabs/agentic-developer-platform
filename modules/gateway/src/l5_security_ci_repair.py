"""Native proof and admission for one CI correction of a retained publication."""

import hashlib
import json
from copy import deepcopy

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_publication_service import KEY as PUBLICATION_KEY
from src.agentauth.task_repository_policy import repository_digest
from src.agentauth.task_repository_publication import TaskChangeManifest
from src.tasks.records import payload_digest, task_ops_partition


def refused(code="remediation_ci_repair_unconfirmed"):
    return HTTPException(409, detail={"code": code})


def closed_validation(repository, task, grant, actor):
    import os

    from src.agentauth.task_recovery_eligibility import _inventory
    from src.tasks.records import task_partition
    from src.tasks.store import _deserialize, _serialize

    identity = {key: task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")}
    identity.update(tenant=actor.org_id, canonical_principal="human:" + actor.user_id)
    if task.get("scope") != {"tenant": actor.org_id, "canonical_principal": identity["canonical_principal"]} or any(
        grant.get(key) != task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")
    ):
        raise refused("remediation_task_cleanup_required")
    table = os.environ.get("ADP_VALIDATION_TABLE", "")
    if not table:
        raise refused("remediation_validation_inventory_unavailable")
    raw = repository._client.get_item(
        TableName=table, Key=_serialize({"event_id": task_partition(task["task_id"]), "arrived_at": "META"}), ConsistentRead=True
    ).get("Item")
    native = _deserialize(raw) if raw else {}
    if (
        native.get("scope") != task["scope"]
        or native.get("runtime_attempt_id") != task["runtime_attempt_id"]
        or native.get("generation") != task["generation"]
        or native.get("validation_closed_attempt") != task["runtime_attempt_id"]
        or native.get("validation_active_operation")
    ):
        raise refused("remediation_validation_cleanup_required")
    jobs = _inventory(repository, table=table, partition=task_partition(task["task_id"]), prefix="VALIDATION#")
    if (
        not 0 < len(jobs) <= 128
        or len(jobs) != int(native.get("validation_operation_count", 0))
        or any(
            job.get("identity") != identity
            or job.get("phase") not in {"completed", "cancelled"}
            or job.get("request_digest") != payload_digest({"identity": identity, "request": job.get("request")})
            for job in jobs
        )
    ):
        raise refused("remediation_validation_cleanup_required")
    return payload_digest({"meta": native, "jobs": jobs})


async def proof(actor, run, receipt, *, db):
    from src.agentauth.task_completion_service import KEY as COMPLETION_KEY
    from src.l5_security_remediation import _task_evidence, publication_ci, task_observation
    from src.tasks.routes import get_store

    task_id = receipt["task_id"]
    observed = await task_observation(actor, run, task_id, receipt["task_request"], db=db)
    if observed.get("state") != "completed" or observed.get("publication") != receipt.get("publication"):
        raise refused()
    ci = await publication_ci(actor, run, receipt, db=db)
    if (
        ci.get("head_revision") != receipt["publication"]["head_revision"]
        or ci.get("state") != "blocked"
        or "required_check_failed" not in ci.get("reason_codes", [])
    ):
        raise refused("remediation_failed_ci_required")
    _, frozen, published, _ = await _task_evidence(actor, run, task_id, receipt["task_request"], db=db)
    if published.get("repair_target") or published.get("publication_operation_id"):
        raise refused("remediation_ci_repair_limit")

    def read():
        artifacts = get_store()
        repository = artifacts.repository
        task = repository.read_task(task_id)
        grant = repository._get_authority("TENANT#" + actor.org_id, f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}") or {}
        stop = task.get("stop_evidence") or {}
        closed = (task.get("child_exit") or {}).get("confirmed") is True or (
            task.get("server_workload_terminated") is True and stop.get("workload_terminated") is True
        )
        if (
            task.get("state") != "completed"
            or not closed
            or task.get("queue_ack_status") != "confirmed"
            or task.get("recovery_required") is not False
            or not task.get("terminal_event_id")
            or not task.get("finalize_digest")
            or grant.get("execution_capacity_released") is not True
            or grant.get("repository_binding") != frozen
        ):
            raise refused("remediation_task_cleanup_required")
        validation_digest = closed_validation(repository, task, grant, actor)
        publication = repository._get(task_ops_partition(task_id), PUBLICATION_KEY) or {}
        completion = repository._get(task_ops_partition(task_id), COMPLETION_KEY) or {}
        if publication.get("result") != published or publication.get("operation_status") != "confirmed" or not completion.get("receipt_id"):
            raise refused()
        intent = publication["binding"]
        record = artifacts.load_artifact(artifact_id=intent["artifact_id"])
        if (
            record is None
            or record.task_id != task_id
            or record.tenant_id != actor.org_id
            or record.owner_principal_id != "human:" + actor.user_id
            or record.version != 1
            or record.content_type != "application/json"
            or record.content_sha256 != intent["artifact_digest"]
            or not 0 < record.content_length <= 262144
        ):
            raise refused("remediation_checkpoint_unconfirmed")
        raw = artifacts.read_artifact(record=record)
        if len(raw) != record.content_length or hashlib.sha256(raw).hexdigest() != record.content_sha256:
            raise refused("remediation_checkpoint_unconfirmed")
        manifest = TaskChangeManifest.model_validate(json.loads(raw))
        manifest.file_changes()
        if (manifest.local_head, manifest.tree, manifest.source_revision) != (
            published["local_head"],
            published["tree"],
            published["source_revision"],
        ):
            raise refused("remediation_checkpoint_unconfirmed")
        checkpoint = {
            "schema_version": "1.0",
            "predecessor_task_id": task_id,
            "manifest": manifest.model_dump(),
            "artifact_id": record.artifact_id,
            "content_sha256": record.content_sha256,
            "board": task.get("task_board"),
            "validation": [deepcopy(completion["result"])],
            "ci": ci,
        }
        return {
            "publication": published,
            "source_completion_sha256": completion["receipt_id"],
            "repository_sha256": repository_digest(frozen),
            "checkpoint": checkpoint,
            "proof": {
                "task_id": task_id,
                "validation_inventory_sha256": validation_digest,
                "completion_sha256": completion["receipt_id"],
                "publication_sha256": payload_digest(published),
                "ci": ci,
            },
        }

    return await run_in_threadpool(read)


async def freeze_target(*, caller, submit, idempotency_key, frozen, db):
    """The public Task request may select only its exact prepared successor."""
    from l5_services.continuum_attempts import resolve_row
    from l5_services.models.evidence import AssessmentResult
    from l5_services.models.run import Run

    from src.agentauth.task_publication_target import validate_target
    from src.auth.l5_owner_delegation import _owner
    from src.l5_continuum_task_source import owner_context
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_security_remediation import source_repository

    selected = submit.get("inputs", {}).get("publication_repair")
    if selected is None:
        return None
    if (
        not caller.principal_id.startswith("human:")
        or submit.get("persona") != "agent-task-gpt-developer"
        or not isinstance(selected, dict)
        or set(selected) != {"attempt_id"}
    ):
        raise refused()
    owner = caller.principal_id.removeprefix("human:")
    payload = submit.get("inputs", {}).get("continuum_remediation") or {}
    result_id, artifact_id = payload.get("result_id"), payload.get("artifact_id")
    result = await db.get(AssessmentResult, (caller.tenant_id, result_id), populate_existing=True)
    run = await db.get(Run, (caller.tenant_id, result.run_id), populate_existing=True) if result else None
    if (
        run is None
        or (run.product_id, run.project_id) != (submit.get("product_id"), submit.get("project_id"))
        or run.input.get("sources") != [payload.get("source_ref")]
    ):
        raise refused()
    root, row, rows = await resolve_row(db, (caller.tenant_id, result_id, artifact_id), owner, attempt_id=selected["attempt_id"], write=True)
    receipt = row.receipt
    if (
        not rows
        or row is not rows[-1]
        or receipt.get("attempt_kind") != "ci_repair"
        or receipt.get("task_request") != submit
        or receipt.get("idempotency_key") != idempotency_key
        or receipt.get("task_id")
        or receipt.get("state") != "reviewed"
    ):
        raise refused("remediation_prepared_request_mismatch")
    target = validate_target(receipt["publication_target"])
    if (target["attempt_id"], target["result_id"], target["artifact_id"], target["repository_sha256"]) != (
        row.attempt_id,
        result_id,
        artifact_id,
        repository_digest(frozen),
    ):
        raise refused()
    actor = owner_context(caller.tenant_id, owner)
    configuration, version = await _owner(GatewayConfigurationBackend(db, actor), run.product_id, run.project_id, "security")
    if (
        configuration.configuration_id != run.configuration_id
        or not version.settings.get("enabled")
        or "vulnerability_remediation" not in version.settings.get("capabilities", [])
    ):
        raise refused("remediation_ci_repair_disabled")
    expected = await source_repository(db, actor, run)
    if any(frozen["binding"].get(key) != value for key, value in expected.items()):
        raise refused("remediation_repository_changed")
    parent = rows[-2] if len(rows) > 1 else root
    fresh = await proof(actor, run, parent.receipt, db=db)
    if any(fresh[key] != target[key] for key in ("source_completion_sha256", "repository_sha256", "publication")):
        raise refused()
    return target


async def stop_ci_observer(backend, run, receipt):
    """Retire only an idle CI reader, in the caller's locked lineage transaction."""
    from datetime import UTC, datetime

    from src.auth.l5_owner_delegation import _owner
    from src.l5_continuation_context import OPERATION, digest, intent
    from src.l5_security_continuation import decorate
    from src.products.models import Product, ProductOperation, Project

    configuration, version = await _owner(backend, run.product_id, run.project_id, "security")
    if (
        configuration.configuration_id != run.configuration_id
        or not version.settings.get("enabled")
        or "vulnerability_remediation" not in version.settings.get("capabilities", [])
    ):
        raise refused("remediation_ci_repair_disabled")
    pointer = receipt.get("continuation")
    if pointer is None:
        return
    for model, identifier in ((Product, run.product_id), (Project, run.project_id)):
        if await backend.db.get(model, (run.tenant_id, identifier), with_for_update=True, populate_existing=True) is None:
            raise refused()
    job = await backend.db.get(ProductOperation, (run.tenant_id, pointer.get("operation_id")), with_for_update=True, populate_existing=True)
    if job is None or job.operation != OPERATION or job.request.get("intent_sha256") != digest(intent(receipt)):
        raise refused()
    payload = receipt["task_request"]["inputs"]["continuum_remediation"]
    await decorate(backend, run, payload["result_id"], payload["artifact_id"], receipt, attempt_id=receipt.get("attempt_id"))
    if job.state == "complete":
        return
    if (
        job.state != "waiting"
        or job.lease_owner is not None
        or job.lease_until is not None
        or (job.receipt or {}).get("stage") != "waiting_ci"
        or (job.receipt or {}).get("reason_code") != "required_check_failed"
    ):
        raise refused("remediation_ci_observer_not_idle")
    job.state, job.retry_at = "complete", None
    job.receipt = {**job.receipt, "stage": "complete", "reason_code": "superseded_for_ci_repair", "prior_ci_observation": deepcopy(job.receipt)}
    job.updated_at = job.completed_at = datetime.now(UTC)
    await backend.db.flush()
