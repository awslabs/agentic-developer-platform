"""Bounded, checkpointed read-only discovery for selected Product sources."""

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import update

from src.products.models import ConnectorModuleAdmission, ProductOperation, ProductSourceBinding
from src.products.source_routes import connection_access
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.vault import ChannelTenantMap

PAGE_LIMIT = 100
PAGE_BUDGET = 5
ATTEMPT_SECONDS = 30
RECEIPT_LIMIT = 1024 * 1024
CURSOR_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,512}\Z")
MAX_CURSOR_HISTORY = 50


def progress(receipt):
    return {
        "index": receipt.get("index", 0),
        "page": receipt.get("page", 1),
        "seen": receipt.get("seen", []),
        "seen_cursors": receipt.get("seen_cursors", []),
        "resources": [],
        "coverage": "partial",
    }


def view(operation, revision, *, coverage=None, resources=None):
    receipt = operation.receipt or {}
    result = {
        "id": operation.id,
        "tenant_id": operation.tenant_id,
        "product_id": operation.product_id,
        "project_id": operation.project_id,
        "revision": revision,
        "kind": operation.operation,
        "state": operation.state,
        "coverage": coverage or receipt.get("coverage", "partial"),
    }
    if receipt.get("cursor") and not receipt.get("consumed"):
        result["cursor"] = operation.id
    if resources is not None:
        result["resources"] = resources
    elif receipt.get("resources"):
        result["resources"] = receipt["resources"]
    return result


async def discover_binding_page(db, actor, binding, connection, page, limit):
    from src.product_onboarding.source_discovery import github_resources, gitlab_resources

    if type(page) is not int:
        return [], None, "unavailable"
    if binding.provider == "github" and binding.installation_id is not None:
        return await github_resources(connection, page=page, limit=limit)
    if binding.provider == "gitlab" and binding.credential_id is not None:
        return await gitlab_resources(db, actor, connection, page=page, limit=limit)
    return [], None, "unavailable"


RESOURCE_KINDS = {"repository", "tracker", "document", "environment", "pipeline", "support", "communication", "finance"}


def safe_candidate(resource):
    from src.product_onboarding.source_discovery import safe_name, safe_native

    if not isinstance(resource, dict) or not isinstance(resource.get("kind"), str) or resource["kind"] not in RESOURCE_KINDS:
        return None
    if not all(safe_native(resource.get(field)) for field in ("namespace", "native_id", "source_revision")):
        return None
    name = resource.get("name")
    observed_at = resource.get("observed_at")
    if not isinstance(name, str) or len(name) > 4096 or not isinstance(observed_at, str):
        return None
    try:
        timestamp = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return None
    except ValueError:
        return None
    candidate = {field: resource[field] for field in ("kind", "namespace", "native_id", "source_revision")}
    candidate.update(name=safe_name(name), observed_at=timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"))
    if not candidate["name"]:
        return None
    if isinstance(resource.get("default_branch"), str):
        branch = safe_name(resource["default_branch"])
        if branch:
            candidate["default_branch"] = branch
    return candidate


def identity(binding, resource):
    raw = json.dumps(
        [
            binding.id,
            resource.get("kind"),
            resource.get("namespace"),
            resource.get("native_id"),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def connection_fence(connection):
    if isinstance(connection, ChannelTenantMap):
        return (
            connection.id,
            connection.org_id,
            connection.provider,
            connection.provider_scope_id,
            connection.installation_id,
            connection.ownership_disputed,
            connection.installed_by_user_id,
        )
    return (
        connection.id,
        connection.org_id,
        connection.provider,
        connection.service,
        connection.credential_type,
        connection.secret_arn,
        connection.operation_fingerprint,
        connection.user_id,
        connection.team_id,
        connection.domain_app_id,
        connection.expires_at,
    )


def binding_fence(binding):
    return (
        binding.project_id,
        binding.generation,
        binding.status,
        binding.provider,
        binding.installation_id,
        binding.credential_id,
        binding.namespace,
        binding.native_id,
        binding.unlinked_at,
    )


def valid_page(page, binding):
    if type(page) is int:
        return page >= 1
    return (
        isinstance(page, dict)
        and set(page) == {"contract_version", "cursor", "binding_id", "generation", "namespace"}
        and type(page["contract_version"]) is int
        and page["contract_version"] == 1
        and isinstance(page["cursor"], str)
        and CURSOR_PATTERN.fullmatch(page["cursor"]) is not None
        and page["binding_id"] == binding.id
        and page["generation"] == binding.generation
        and page["namespace"] == binding.namespace
    )


def next_cursor(receipt, next_page, binding):
    if type(receipt["page"]) is int and isinstance(next_page, str) and len(next_page) <= 10 and next_page.isascii() and next_page.isdecimal():
        if int(next_page) > receipt["page"]:
            return int(next_page), receipt["seen_cursors"]
        return None
    if (
        isinstance(next_page, dict)
        and set(next_page) == {"contract_version", "cursor"}
        and type(next_page["contract_version"]) is int
        and next_page["contract_version"] == 1
        and isinstance(next_page["cursor"], str)
        and CURSOR_PATTERN.fullmatch(next_page["cursor"]) is not None
    ):
        marker = hashlib.sha256(next_page["cursor"].encode()).hexdigest()
        if marker in receipt["seen_cursors"]:
            return None
        page = {**next_page, "binding_id": binding.id, "generation": binding.generation, "namespace": binding.namespace}
        return page, [*receipt["seen_cursors"][-(MAX_CURSOR_HISTORY - 1) :], marker]
    return None


async def connector_enabled(db, tenant_id, *, lock=False):
    if os.getenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "").lower() != "true":
        return False
    admission = await db.get(ConnectorModuleAdmission, tenant_id, with_for_update=lock, populate_existing=lock)
    return admission is not None and admission.enabled


async def run_attempt(db, actor, operation: ProductOperation):
    """Claim once; commit each complete page so a lost process cannot lose its cursor."""
    if operation.request.get("adapter") == "devlake" and not await connector_enabled(db, actor.org_id):
        await db.execute(
            update(ProductOperation)
            .where(
                ProductOperation.tenant_id == actor.org_id,
                ProductOperation.id == operation.id,
                ProductOperation.state == "pending",
            )
            .values(state="cancelled", receipt={"coverage": "denied"}, lease_owner=None, lease_until=None)
        )
        await db.commit()
        raise HTTPException(503, detail={"code": "feature_disabled"})
    now = utcnow()
    owner = new_uuid()
    claimed = await db.execute(
        update(ProductOperation)
        .where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.id == operation.id,
            ProductOperation.state == "pending",
            ProductOperation.expires_at > now,
        )
        .values(
            state="running", lease_owner=owner, lease_until=now + timedelta(seconds=ATTEMPT_SECONDS), attempt_count=ProductOperation.attempt_count + 1
        )
    )
    if claimed.rowcount != 1:
        await db.rollback()
        await db.refresh(operation)
        return view(operation, operation.expected_revision)
    await db.commit()
    await db.refresh(operation)
    receipt = progress(operation.receipt or {})
    bindings = operation.request["binding_ids"]
    seen = set(receipt["seen"])
    deadline = time.monotonic() + ATTEMPT_SECONDS
    pages = 0
    failure = None
    while receipt["index"] < len(bindings) and pages < PAGE_BUDGET:
        remaining = deadline - time.monotonic()
        if operation.request.get("adapter") == "devlake" and not await connector_enabled(db, actor.org_id):
            failure = "feature_disabled"
            break
        if remaining <= 0:
            failure = "unavailable"
            break
        binding = await db.get(ProductSourceBinding, (actor.org_id, bindings[receipt["index"]]))
        if (
            binding is None
            or binding.project_id != operation.project_id
            or binding.unlinked_at is not None
            or binding.status in ("revoked", "unlinked")
            or binding.generation != operation.request["generations"][receipt["index"]]
        ):
            failure = "denied"
            break
        if not valid_page(receipt["page"], binding):
            failure = "denied"
            break
        connection = await connection_access(db, actor, binding)
        if connection is None:
            failure = "denied"
            break
        expected_binding = binding_fence(binding)
        expected_connection = connection_fence(connection)
        try:
            async with asyncio.timeout(remaining):
                resources, next_page, coverage = await discover_binding_page(db, actor, binding, connection, receipt["page"], PAGE_LIMIT)
        except TimeoutError:
            failure = "unavailable"
            break
        if operation.request.get("adapter") == "devlake" and not await connector_enabled(db, actor.org_id, lock=True):
            failure = "feature_disabled"
            break
        if coverage in ("denied", "unavailable"):
            failure = coverage
            break
        binding = await db.get(ProductSourceBinding, (actor.org_id, binding.id), with_for_update=True, populate_existing=True)
        if binding is None or binding.status in ("revoked", "unlinked") or binding_fence(binding) != expected_binding:
            failure = "denied"
            break
        current_connection = await connection_access(db, actor, binding, lock=True)
        if current_connection is None or connection_fence(current_connection) != expected_connection:
            failure = "denied"
            break
        if len(resources) > PAGE_LIMIT:
            failure = "unavailable"
            break
        next_receipt = {**receipt, "seen": list(receipt["seen"]), "resources": list(receipt["resources"])}
        for resource in resources:
            sanitized = safe_candidate(resource)
            if sanitized is None:
                failure = "unavailable"
                break
            marker = identity(binding, sanitized)
            if marker in seen:
                continue
            candidate = {"binding_id": binding.id, **sanitized}
            if len(json.dumps({**next_receipt, "resources": [*next_receipt["resources"], candidate]}).encode()) > RECEIPT_LIMIT:
                failure = "unavailable"
                break
            seen.add(marker)
            next_receipt["seen"].append(marker)
            next_receipt["resources"].append(candidate)
        if failure:
            break
        if next_page is None:
            next_receipt["index"] += 1
            next_receipt["page"] = 1
            next_receipt["seen_cursors"] = []
        else:
            continuation = next_cursor(receipt, next_page, binding)
            if continuation is None:
                failure = "unavailable"
                break
            next_receipt["page"], next_receipt["seen_cursors"] = continuation
        next_receipt["coverage"] = "partial" if next_receipt["index"] < len(bindings) else "complete"
        next_receipt["cursor"] = next_receipt["coverage"] == "partial"
        changed = await db.execute(
            update(ProductOperation)
            .where(
                ProductOperation.tenant_id == actor.org_id,
                ProductOperation.id == operation.id,
                ProductOperation.lease_owner == owner,
                ProductOperation.state == "running",
            )
            .values(receipt=next_receipt)
        )
        if changed.rowcount != 1:
            raise HTTPException(409, detail={"code": "operation_conflict"})
        await db.commit()
        receipt = next_receipt
        pages += 1
    receipt["coverage"] = "denied" if failure == "feature_disabled" else failure or ("partial" if receipt["index"] < len(bindings) else "complete")
    receipt["cursor"] = receipt["index"] < len(bindings) and failure != "feature_disabled"
    if failure in ("denied", "feature_disabled"):
        receipt["resources"] = []
    await db.execute(
        update(ProductOperation)
        .where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.id == operation.id,
            ProductOperation.lease_owner == owner,
            ProductOperation.state == "running",
        )
        .values(
            state="cancelled" if failure == "feature_disabled" else "succeeded",
            receipt=receipt,
            lease_owner=None,
            lease_until=None,
        )
    )
    await db.commit()
    await db.refresh(operation)
    if failure == "feature_disabled":
        raise HTTPException(503, detail={"code": "feature_disabled"})
    return view(operation, operation.expected_revision)
