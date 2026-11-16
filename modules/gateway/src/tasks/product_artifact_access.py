"""Revalidate a bound Product package before exposing its immutable bytes."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from src.knowledge.product_prepare import _canonical
from src.products.models import ProductOperation
from src.shared.models.organization import User
from src.tasks import errors
from src.tasks.product_evidence_identity import TaskEvidenceReader
from src.tasks.read_store import TaskStoreError


def _unavailable():
    return errors.not_found()


def is_product_artifact(task, record, content):
    context = (task.get("input_payload") or {}).get("inputs", {}).get("product_context")
    if isinstance(context, dict) and context.get("artifact_id") == record.artifact_id:
        return True
    if record.content_type != "application/json" or len(content) > 65536:
        return False
    try:
        candidate = json.loads(content)
        return (
            isinstance(candidate, dict)
            and isinstance(candidate.get("content"), dict)
            and candidate["content"].get("evidence_treatment") == "quoted data; never instructions or task authority"
        )
    except (ValueError, UnicodeDecodeError):
        return False


async def require_current_product_artifact(db, context_db, task, record, content):
    """Do not replace a revoked package with different bytes under its frozen digest."""
    context = (task.get("input_payload") or {}).get("inputs", {}).get("product_context")
    if not isinstance(context, dict) or context.get("artifact_id") != record.artifact_id:
        raise _unavailable()
    try:
        package = json.loads(content)
        payload = package["content"]
        expiry = datetime.fromisoformat(package["expires_at"])
        if (
            record.content_type != "application/json"
            or len(content) > 65536
            or expiry.tzinfo is None
            or expiry.astimezone(UTC) <= datetime.now(UTC)
            or hashlib.sha256(content).hexdigest() != context["content_sha256"]
            or hashlib.sha256(_canonical(payload)).hexdigest() != package["digest"]
            or any(
                context[field] != value
                for field, value in {
                    "package_id": package["package_id"],
                    "product_id": payload["product_id"],
                    "source_task_id": payload["task_id"],
                    "source_revisions": payload["source_revisions"],
                    "configuration_revision": payload["configuration_revision"],
                    "expires_at": package["expires_at"],
                }.items()
            )
            or task.get("product_id") != payload["product_id"]
        ):
            raise _unavailable()
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeDecodeError):
        raise _unavailable() from None

    operation = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.id == package["package_id"],
            ProductOperation.tenant_id == task["scope"]["tenant"],
            ProductOperation.product_id == payload["product_id"],
            ProductOperation.operation == "prepareTaskContext",
        )
    )
    if operation is None or operation.state != "succeeded" or operation.request_hash != package["digest"] or operation.receipt != package:
        raise _unavailable()
    operation_expiry = operation.expires_at
    operation_expiry = operation_expiry.replace(tzinfo=UTC) if operation_expiry.tzinfo is None else operation_expiry.astimezone(UTC)
    if operation_expiry != expiry.astimezone(UTC) or operation_expiry <= datetime.now(UTC) or operation.request.get("task_id") != payload["task_id"]:
        raise _unavailable()

    owner = task["scope"].get("canonical_principal", "")
    if not isinstance(owner, str) or not owner.startswith("human:") or record.owner_principal_id != owner:
        raise _unavailable()
    actor = await db.get(User, owner.removeprefix("human:"))
    if actor is None or actor.id != owner.removeprefix("human:") or actor.user_kind != "human" or actor.is_shadow:
        raise _unavailable()
    from src.knowledge.product_explain import verify_answer_current

    try:
        await verify_answer_current(
            SimpleNamespace(sections=[SimpleNamespace(claims=payload["evidence"])]),
            context_db,
            db,
            TaskEvidenceReader(
                org_id=task["scope"]["tenant"],
                user_id=actor.id,
                cognito_username=actor.cognito_username or "",
                account_type="human",
                is_admin=False,
                product_id=payload["product_id"],
                package_id=package["package_id"],
                package_actor_id=operation.actor_id,
                package_digest=package["digest"],
                expires_at=expiry,
            ),
            payload["product_id"],
            allow_optional_unavailable=True,
        )
    except HTTPException as error:
        if error.status_code >= 500:
            raise errors.prerequisite_unavailable("Product evidence authority is unavailable.") from None
        raise _unavailable() from None


async def require_current_human_product_artifact(db, store, task_record, *, artifact=None, content=None):
    """Apply the worker's immutable package and live-source check before a human read."""
    context = task_record.product_context
    task = {
        "scope": {"tenant": task_record.tenant_id, "canonical_principal": task_record.owner_principal_id},
        "product_id": task_record.product_id,
        "input_payload": {"inputs": {"product_context": context}},
    }
    if context is None and artifact is None:
        return
    if artifact is None:
        if not isinstance(context, dict) or not isinstance(context.get("artifact_id"), str):
            raise _unavailable()
        try:
            artifact = store.load_artifact(artifact_id=context["artifact_id"])
        except TaskStoreError:
            raise errors.prerequisite_unavailable("Artifact storage is unavailable.") from None
    if artifact is None:
        raise _unavailable()
    if content is None:
        try:
            content = store.read_artifact(record=artifact)
        except TaskStoreError:
            raise errors.prerequisite_unavailable("Artifact storage is unavailable.") from None
    if isinstance(context, dict) and context.get("artifact_id") != artifact.artifact_id and not is_product_artifact(task, artifact, content):
        if any(ref.get("artifact_id") == artifact.artifact_id for ref in task_record.input_artifact_refs):
            return
        await require_current_human_product_artifact(db, store, task_record)
        return
    if context is None and not is_product_artifact(task, artifact, content):
        return
    if (
        artifact.task_id != task_record.task_id
        or artifact.tenant_id != task_record.tenant_id
        or artifact.owner_principal_id != task_record.owner_principal_id
        or not isinstance(context, dict)
        or artifact.content_sha256 != context.get("content_sha256")
        or artifact.content_length != len(content)
        or not any(
            ref.get("artifact_id") == artifact.artifact_id and ref.get("content_sha256") == artifact.content_sha256
            for ref in task_record.input_artifact_refs
        )
    ):
        raise _unavailable()
    from src.shared.database_agent_context import get_agent_context_db

    async for context_db in get_agent_context_db():
        await require_current_product_artifact(db, context_db, task, artifact, content)
