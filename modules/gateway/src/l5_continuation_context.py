"""Local continuation authority: a retained intent plus the current worker lease.

This is not authentication and never creates an owner token. Only the durable
controller, or its already admitted source-capture child, installs this context.
Ordinary owner, repository, execution and budget checks still run independently.
"""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from fastapi import HTTPException
from l5_services.continuum_attempts import resolve_row

from src.products.models import Product, ProductOperation, Project

OPERATION = "continueContinuumRemediation"
SCHEMA = "continuum-continuation/v1"
_CURRENT = ContextVar("continuum_continuation", default=None)


def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def intent(receipt):
    return {name: receipt.get(name) for name in ("task_id", "task_request", "auto_rescan", "delivery_mode")}


def refused(code="remediation_continuation_changed"):
    return HTTPException(409, detail={"code": code})


@dataclass(frozen=True)
class ContinuationScope:
    tenant_id: str
    operation_id: str
    request_hash: str
    expires_at: datetime
    lease_owner: str | None = None
    capture_identity: tuple[str, str, str] | None = None


@contextmanager
def context(scope):
    token = _CURRENT.set(scope)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def deadline():
    scope = _CURRENT.get()
    return scope.expires_at if scope else None


def capture_reference():
    scope = _CURRENT.get()
    if scope is None:
        return None
    return {
        "schema": SCHEMA,
        "tenant_id": scope.tenant_id,
        "operation_id": scope.operation_id,
        "request_hash": scope.request_hash,
        "expires_at": scope.expires_at.isoformat(),
    }


def capture_context(reference, identity):
    if (
        not isinstance(reference, dict)
        or set(reference) != {"schema", "tenant_id", "operation_id", "request_hash", "expires_at"}
        or reference["schema"] != SCHEMA
        or reference["tenant_id"] != identity[0]
    ):
        raise refused()
    try:
        expires = datetime.fromisoformat(reference["expires_at"])
        if expires.tzinfo is None:
            raise ValueError()
    except (TypeError, ValueError):
        raise refused() from None
    return context(
        ContinuationScope(reference["tenant_id"], reference["operation_id"], reference["request_hash"], expires, capture_identity=identity)
    )


async def fence(db, *, read_only=False, seal=False):
    scope = _CURRENT.get()
    if scope is None:
        return None
    # Root precedes native authorization. Product lifecycle changes lock Product
    # before cancelling operations, so acquire Product/Project before the lease.
    selected = await db.get(ProductOperation, (scope.tenant_id, scope.operation_id), populate_existing=True)
    if selected is None or selected.operation != OPERATION or selected.request_hash != scope.request_hash:
        raise refused()
    request = selected.request
    if digest(request) != scope.request_hash or (selected.product_id, selected.project_id) != (request.get("product_id"), request.get("project_id")):
        raise refused()
    _, row, _ = await resolve_row(
        db, (scope.tenant_id, request["result_id"], request["artifact_id"]), selected.actor_id, attempt_id=request.get("attempt_id"), write=True
    )
    if request.get("publication_operation_id") != (row.receipt.get("publication_phase") or {}).get("operation_id"):
        raise refused()
    if request.get("publication_ref_recovery_operation_id") != (row.receipt.get("publication_ref_recovery") or {}).get("operation_id"):
        raise refused()
    if request.get("publication_amendment_operation_id") and request["publication_amendment_operation_id"] != (
        row.receipt.get("publication_amendment") or {}
    ).get("operation_id"):
        raise refused()
    if digest(intent(row.receipt)) != request["intent_sha256"]:
        raise refused()
    pointer = row.receipt.get("continuation")
    if (
        not isinstance(pointer, dict)
        or pointer.get("schema") != SCHEMA
        or pointer.get("mode") != "server"
        or pointer.get("operation_id") != scope.operation_id
    ):
        raise refused()
    for model, identifier in ((Product, selected.product_id), (Project, selected.project_id)):
        if await db.get(model, (scope.tenant_id, identifier), with_for_update=True, populate_existing=True) is None:
            raise refused()
    job = await db.get(ProductOperation, (scope.tenant_id, scope.operation_id), populate_existing=True, with_for_update=True)
    now = datetime.now(UTC)
    if (
        job.request_hash != scope.request_hash
        or aware(job.expires_at) != aware(scope.expires_at)
        or job.state not in {"running", "waiting", "unknown"}
    ):
        raise refused()
    if scope.capture_identity is None:
        if job.state != "running" or job.lease_owner != scope.lease_owner or job.lease_until is None or aware(job.lease_until) <= now:
            raise refused("remediation_continuation_lease_changed")
    else:
        # A child does not inherit an expired controller lease. It must hold its
        # own capture lease and remain bound to the original parent intent.
        from src.products.source_capture_jobs import current_capture

        # Source revocation locks the source before its capture operation. The
        # native capture callback/final admission seal the child only after
        # acquiring those source locks; initial intent checks never invert them.
        child = await current_capture(db, scope.capture_identity, seal=seal)
        if (
            child.request_hash != digest(child.request)
            or child.request.get("continuation") != capture_reference()
            or (child.actor_id, child.product_id, child.project_id) != (job.actor_id, job.product_id, job.project_id)
            or child.request.get("admission_key") != ((row.receipt.get("rescan_plan") or {}).get("idempotency_key"))
            or child.request.get("run_input") != ((row.receipt.get("rescan_workflow") or {}).get("run_input"))
        ):
            raise refused()
    if not read_only and aware(job.expires_at) <= now:
        raise refused("remediation_continuation_expired")
    return job
