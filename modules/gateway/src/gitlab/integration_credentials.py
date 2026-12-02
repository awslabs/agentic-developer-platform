"""Dedicated managed-GitLab credentials for AWS DevOps code review.

Only the home reconciler mints credentials. SQL and API responses contain intent
and safe identity metadata; tokens remain in a separate, restricted secret.
"""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import select

from src.gitlab.admin_client import ProvisioningError
from src.gitlab.automation_credentials import CredentialStore, expired_soon, verify_token
from src.gitlab.config import environment
from src.gitlab.home_models import ProductGitlabHome, ProductGitlabIntegrationCredential
from src.gitlab.homes import home_view, scoped_product
from src.knowledge.product_access import require_product_access
from src.shared.models.base import utcnow

PURPOSE = "aws_devops_code_review"
# AWS's GitLab connection guide requires this exact scope set, including its
# own token rotation. No Developer credential or human PAT is repurposed.
SCOPES = ["read_repository", "read_virtual_registry", "read_registry", "api", "self_rotate"]


def view(row):
    return {
        "native_project_id": row.native_project_id,
        "purpose": row.purpose,
        "enabled": row.enabled,
        "revision": row.revision,
        "status": row.status,
        "repository": row.repository,
        "agent_user_id": row.agent_user_id,
        "credential_expires_at": row.credential_expires_at.isoformat() if row.credential_expires_at else None,
        "error_code": row.error_code,
        "checked_at": row.checked_at.isoformat() if row.checked_at else None,
    }


def check_record(record, product, home, project, row):
    if (
        not isinstance(record, dict)
        or any(
            record.get(k) != v
            for k, v in {
                "instance": home.instance_url,
                "project_id": project["id"],
                "product_id": product.id,
                "tenant_id": product.tenant_id,
                "purpose": PURPOSE,
                "access_level": 40,
                "repository": project["path_with_namespace"],
            }.items()
        )
        or type(record.get("user_id")) is not int
        or row.agent_user_id is not None
        and row.agent_user_id != record["user_id"]
        or set(record.get("scopes", [])) != set(SCOPES)
        or not record.get("token")
        or not record.get("token_id")
        or not record.get("expires_at")
    ):
        raise ProvisioningError("integration_credential_identity_changed")


async def prepare_one(admin, store, product, home, project, row):
    # Exact descendant, private repository and unchanged namespace are checked
    # before the secret container or any token is touched.
    if (
        project.get("id") != row.native_project_id
        or project.get("archived")
        or project.get("visibility") != "private"
        or not project.get("path_with_namespace", "").startswith(home.full_path + "/")
        or row.repository is not None
        and row.repository != project["path_with_namespace"]
    ):
        raise ProvisioningError("integration_repository_not_owned")
    # GitLab's per-project container_registry_enabled flag can be true while
    # the instance registry is disabled. The Projects API exposes this prefix
    # only when the instance registry is enabled; without it GitLab rejects
    # AWS's required read_registry scope for BOTH project and personal tokens.
    # Check before creating a secret container or attempting token creation.
    prefix = project.get("container_registry_image_prefix")
    if not isinstance(prefix, str) or not prefix.strip():
        raise ProvisioningError("gitlab_container_registry_required")
    arn = await store.container(row.native_project_id, product, integration=True)
    if row.credential_ref is not None and row.credential_ref != arn:
        raise ProvisioningError("integration_credential_identity_changed")
    raw = await store.read(arn)
    record = json.loads(raw) if raw else None
    if record is None:
        if row.agent_user_id is not None:
            raise ProvisioningError("integration_credential_missing")
        identity = json.dumps([product.tenant_id, product.id, row.native_project_id, PURPOSE], separators=(",", ":"))
        name = "adp-devops-review-" + sha256(identity.encode()).hexdigest()[:32]
        candidates = [t for t in await admin.pages(f"projects/{row.native_project_id}/access_tokens") if t.get("name") == name]
        if candidates:
            # GitLab does not return a token again. Never duplicate a creation
            # with a lost response or overwrite the existing Developer secret.
            raise ProvisioningError("integration_credential_outcome_unknown")
        expiry = (datetime.now(UTC) + timedelta(days=30)).date().isoformat()
        created = await admin.request(
            "POST",
            f"projects/{row.native_project_id}/access_tokens",
            json={
                "name": name,
                "scopes": SCOPES,
                "access_level": 40,
                "expires_at": expiry,
            },
        )
        record = {
            "instance": home.instance_url,
            "project_id": row.native_project_id,
            "product_id": product.id,
            "tenant_id": product.tenant_id,
            "purpose": PURPOSE,
            "repository": project["path_with_namespace"],
            "access_level": 40,
            "scopes": SCOPES,
            "user_id": created["user_id"],
            "token_id": created["id"],
            "token": created["token"],
            "expires_at": expiry + "T00:00:00Z",
        }
        # Persist before follow-up reads so readback failures do not lose the
        # only copy of a successfully minted secret. Never expose the value.
        await store.write(arn, json.dumps(record, sort_keys=True))
    check_record(record, product, home, project, row)
    if row.agent_user_id is None:
        await verify_token(admin, record["token"], record["user_id"], row.native_project_id)
    row.repository, row.agent_user_id, row.credential_ref = project["path_with_namespace"], record["user_id"], arn
    row.credential_expires_at = datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00"))
    await admin.project_bot_scope(record["user_id"], row.native_project_id)
    user = await admin.request("GET", f"users/{record['user_id']}")
    if user.get("state") != "active":
        raise ProvisioningError("integration_bot_inactive")
    tokens = await admin.pages("personal_access_tokens", user_id=record["user_id"])
    active = [t for t in tokens if not t.get("revoked") and t.get("active") is not False]
    if not active:
        row.status, row.error_code = "expired", "integration_credential_expired"
        return None
    if any(set(t.get("scopes", [])) != set(SCOPES) for t in active):
        raise ProvisioningError("integration_token_scopes_changed")
    await admin.project_member(row.native_project_id, record["user_id"], 40)
    # AWS owns self-rotation after registration. An expired original token must
    # not retire that still-scoped provider identity; it only blocks re-export
    # of the old secret for another registration. Explicit disable revokes all.
    original_active = any(t.get("id") == record["token_id"] for t in active)
    expired = expired_soon(record["expires_at"], 0) or not original_active
    row.status = "expired" if expired else "ready"
    row.error_code = "integration_credential_expired" if expired else None
    row.checked_at = utcnow()
    return {"project_id": row.native_project_id, "user_id": record["user_id"], "repo": row.repository, "purpose": PURPOSE}


async def retire_one(admin, store, product, home, row):
    if row.agent_user_id is None:
        # Recover a persisted secret whose SQL readback was interrupted. Do not
        # create a secret container while disabling and never touch the normal
        # Developer bot's credential location.
        secret_id = f"adp/{environment()}/gitlab-automation/project-{row.native_project_id}-aws-devops-code-review"
        raw = await store.read(row.credential_ref or secret_id)
        if raw:
            project = await admin.request("GET", f"projects/{row.native_project_id}")
            if not project.get("path_with_namespace", "").startswith(home.full_path + "/"):
                raise ProvisioningError("integration_repository_not_owned")
            record = json.loads(raw)
            check_record(record, product, home, project, row)
            row.agent_user_id, row.repository = record["user_id"], project["path_with_namespace"]
    if row.agent_user_id is not None:
        await admin.project_bot_scope(row.agent_user_id, row.native_project_id)
        user = await admin.request("GET", f"users/{row.agent_user_id}")
        if user.get("state") != "blocked":
            await admin.request("POST", f"users/{row.agent_user_id}/block")
        for token in await admin.pages("personal_access_tokens", user_id=row.agent_user_id):
            if not token.get("revoked"):
                await admin.request("DELETE", f"personal_access_tokens/{token['id']}", missing=True)
        after = await admin.request("GET", f"users/{row.agent_user_id}")
        remaining = await admin.pages("personal_access_tokens", user_id=row.agent_user_id)
        if after.get("state") != "blocked" or any(not t.get("revoked") for t in remaining):
            raise ProvisioningError("integration_retirement_not_verified")
    row.status, row.error_code, row.checked_at = "disabled", None, utcnow()


async def prepare_integrations(db, admin, product, home, *, store=None):
    rows = (
        await db.scalars(
            select(ProductGitlabIntegrationCredential)
            .where(
                ProductGitlabIntegrationCredential.tenant_id == product.tenant_id,
                ProductGitlabIntegrationCredential.product_id == product.id,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if not rows:
        return []
    store = store or CredentialStore()
    projects = {p["id"]: p for p in await admin.pages(f"groups/{home.group_id}/projects", include_subgroups="true", with_shared="false")}
    result = []
    for row in rows:
        try:
            if not row.enabled or product.archived_at or product.lifecycle_status == "retired":
                await retire_one(admin, store, product, home, row)
                continue
            if row.native_project_id not in projects:
                raise ProvisioningError("integration_repository_not_owned")
            project = await admin.request("GET", f"projects/{row.native_project_id}")
            bot = await prepare_one(admin, store, product, home, project, row)
            if bot is not None:
                result.append(bot)
        except ProvisioningError as error:
            row.status, row.error_code, row.checked_at = "error", str(error), utcnow()
            # Retain existing identities only after proving the same exact
            # project-bound bot. Transient secret failures must not destroy a
            # previously installed provider connection.
            if row.agent_user_id is not None and row.enabled and row.native_project_id in projects:
                project = projects[row.native_project_id]
                if project.get("path_with_namespace") != row.repository or not row.repository.startswith(home.full_path + "/"):
                    raise
                await admin.project_bot_scope(row.agent_user_id, row.native_project_id)
                result.append({"project_id": row.native_project_id, "user_id": row.agent_user_id, "repo": row.repository, "purpose": PURPOSE})
    return result


async def selected_credential(db, actor, product_id, native_project_id):
    """Use the original owner path; no platform-admin visibility override."""
    await require_product_access(db, actor, product_id, write=True)
    product, _ = await scoped_product(db, actor, product_id)
    home = await db.get(ProductGitlabHome, (actor.org_id, product_id), populate_existing=True)
    if home is None or (await home_view(db, product, home.instance_url)).get("status") != "ready":
        raise HTTPException(409, detail={"code": "gitlab_home_not_ready"})
    row = await db.get(ProductGitlabIntegrationCredential, (actor.org_id, product_id, native_project_id, PURPOSE), populate_existing=True)
    if (
        row is None
        or not row.enabled
        or row.status != "ready"
        or row.checked_at is None
        or (utcnow() - row.checked_at.replace(tzinfo=UTC)).total_seconds() > 180
        or row.credential_expires_at is None
        or row.credential_expires_at.replace(tzinfo=UTC) <= utcnow()
    ):
        raise HTTPException(409, detail={"code": "devops_gitlab_credential_not_ready"})
    try:
        raw = await CredentialStore().read(row.credential_ref)
        record = json.loads(raw) if raw else None
        check_record(record, product, home, {"id": native_project_id, "path_with_namespace": row.repository}, row)
        # This read runs with the dedicated credential, not an administrator.
        from src.gitlab.admin_client import GitlabAdmin

        client = GitlabAdmin(home.instance_url, record["token"])
        try:
            user = await client.request("GET", "user")
            if user.get("id") != row.agent_user_id or user.get("is_admin"):
                raise ProvisioningError("integration_credential_identity_changed")
        finally:
            await client.http.aclose()
        return row, record
    except (ProvisioningError, ValueError, TypeError):
        raise HTTPException(409, detail={"code": "devops_gitlab_credential_unverified"}) from None
