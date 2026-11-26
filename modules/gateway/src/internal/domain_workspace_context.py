"""Discover registered workspaces for a backend-authorized Product context.

This is read-only context, not execution admission or provider authorization.
The registered receipt and exact current human grant remain authoritative.
"""

import asyncio
import json
from collections import Counter

from fastapi import HTTPException
from sqlalchemy import select

from src.internal.domain_operation_store import bindings, domain_connect
from src.internal.domain_registered_target import registered_target
from src.shared.identity.workspaces import login_subject_for_user
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import User

MAX_ROWS = 64
MAX_CONTEXT_BYTES = 16384
LOOKUP_TIMEOUT_SECONDS = 6
READ_PERMISSIONS = frozenset({"workspace:read", "workspace:spend", "workspace:provision", "workspace:renew_credential", "workspace:administer"})


def _result(status, *, code=None, workspaces=None):
    result = {"status": status, "workspaces": workspaces or []}
    if code:
        result["code"] = code
    return result


async def resolve_authorized_workspace_context(db, *, tenant_id: str, human_id: str, work_context: dict) -> dict:
    """Consume trusted ingress/run scope after live Product authorization.

    The caller must supply backend-verified tenant, human and Product/Project
    scope, never fields taken directly from an issue or queue message. This
    helper adds workspace discovery; it never chooses or authorizes a Product.
    An incomplete scan returns no choices. Unavailable dependencies disclose no
    database errors, connection details, credentials, or partially read choices.
    """
    if not isinstance(work_context, dict) or work_context.get("schema_version") != 1 or work_context.get("status") != "resolved":
        return _result("unbound")
    product, project = work_context.get("product"), work_context.get("project")
    if not isinstance(product, dict) or not isinstance(project, dict):
        return _result("unbound")
    product_id, project_id = product.get("id"), project.get("id")
    if not isinstance(product_id, str) or not product_id or not isinstance(project_id, str) or not project_id:
        return _result("unbound")
    if not isinstance(tenant_id, str) or not tenant_id or not isinstance(human_id, str) or not human_id:
        return _result("unavailable", code="workspace_authority_unavailable")
    try:
        async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
            return await _lookup(db, tenant_id, human_id, product_id, project_id)
    except Exception:
        # Cancellation is a BaseException and continues to propagate. This
        # optional domain lookup must not break otherwise valid Product context.
        return _result("unavailable", code="workspace_lookup_unavailable")


async def _lookup(db, tenant_id, human_id, product_id, project_id):
    user = await db.get(User, human_id, populate_existing=True)
    if user is None or user.org_id != tenant_id or user.user_kind != "human" or user.is_shadow:
        return _result("unavailable", code="workspace_authority_unavailable")
    membership = await db.scalar(
        select(TenantMembership.id)
        .where(
            TenantMembership.user_id == user.id,
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.revoked_at.is_(None),
        )
        .limit(1)
    )
    # is_active is the UI tenant selection, not membership revocation.
    if not membership:
        return _result("unavailable", code="workspace_authority_unavailable")
    subject = await login_subject_for_user(db, user)
    if not subject:
        return _result("unavailable", code="workspace_authority_unavailable")
    candidates = [item for item in bindings() if item.domain == "superplane" and item.adp_org_id == tenant_id]
    if not candidates:
        return _result("unbound")
    if len(candidates) != 1:
        return _result("unavailable", code="workspace_binding_ambiguous")
    binding = candidates[0]
    async with domain_connect(binding) as connection:
        rows = await connection.fetch(
            "SELECT w.id::text AS workspace_id, w.operation_request_json, g.permissions, g.revoked_at "
            "FROM workspaces w LEFT JOIN workspace_grants g ON g.workspace_id=w.id AND g.org_id=w.org_id "
            "AND g.principal=$2 AND g.principal_type='human' WHERE w.org_id::text=$1 AND w.status='registered' "
            "ORDER BY w.id LIMIT $3",
            binding.org_id,
            subject,
            MAX_ROWS + 1,
        )
    if len(rows) > MAX_ROWS:
        return _result("unavailable", code="workspace_lookup_limit")
    counts = Counter(row["workspace_id"] for row in rows)
    choices = []
    product_access_checked = False
    for row in rows:
        if counts[row["workspace_id"]] != 1:
            continue
        permissions = row["permissions"]
        explicit_access = row["revoked_at"] is None and isinstance(permissions, str) and bool(READ_PERMISSIONS.intersection(permissions.split()))
        try:
            raw = row["operation_request_json"]
            if not isinstance(raw, str) or len(raw) > 65536:
                continue
            receipt = json.loads(raw)
            if not isinstance(receipt, dict) or (receipt.get("product_id"), receipt.get("project_id")) != (product_id, project_id):
                continue
            target = await registered_target(
                binding,
                {"workspace_id": row["workspace_id"]},
                account=receipt["aws_account_id"],
                credential_id=receipt["credential_reference_id"],
                region=None,
                require_management=not explicit_access,
            )
            if not explicit_access and not product_access_checked:
                from src.auth.product_aws_authority import current_project, require_product_member

                await require_product_member(db, user_id=human_id, org_id=tenant_id, product_id=product_id)
                await current_project(db, org_id=tenant_id, product_id=product_id, project_id=project_id)
                product_access_checked = True
            # The authoritative second read can have changed since discovery.
            if (target["product_id"], target["project_id"]) != (product_id, project_id):
                continue
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        except HTTPException as exc:
            if exc.status_code == 403:
                continue
            raise
        choices.append({"id": row["workspace_id"], "name": target["name"]})
        if len(json.dumps(choices, ensure_ascii=True).encode()) > MAX_CONTEXT_BYTES:
            return _result("unavailable", code="workspace_lookup_limit")
    if not choices:
        return _result("unavailable", code="workspace_not_found")
    choices.sort(key=lambda item: (item["name"], item["id"]))
    if len(choices) > 1:
        return _result("selection_required", workspaces=choices)
    return {**_result("resolved", workspaces=choices), "selected_workspace_id": choices[0]["id"]}
