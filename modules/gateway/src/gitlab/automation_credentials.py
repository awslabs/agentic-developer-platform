"""Overlapping token renewal: verify and durably store before retiring anything.

Renewal creates another PAT for the same dedicated identity. GitLab's rotate API
revokes the old token immediately and is deliberately unsuitable for active jobs.
Old credentials expire naturally within the renewal window (seven days for bots,
fourteen for the administrator); no run ever needs an administrator credential.
"""

import asyncio
import json
import os
import re
import secrets
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import ClientError

from src.gitlab.admin_client import GitlabAdmin, ProvisioningError
from src.gitlab.automation_registry import identity
from src.gitlab.config import environment, region


def expired_soon(value, days):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=UTC) <= datetime.now(UTC) + timedelta(days=days)


def credential_access():
    """Validate the canonical writer/readers before any provider mutation."""
    writer = os.getenv("ADP_GITLAB_AUTOMATION_WRITER_ROLE")
    raw = os.getenv("ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS")
    if writer is None and raw is None:
        return None
    try:
        readers = json.loads(raw)
        match = re.fullmatch(r"arn:aws:iam::(\d{12}):role/[A-Za-z0-9+=,.@_/-]+", writer)
        if not match or not isinstance(readers, list) or not readers or writer not in readers or len(set(readers)) != len(readers):
            raise ValueError()
        if any(not isinstance(role, str) or not re.fullmatch(rf"arn:aws:iam::{match[1]}:role/[A-Za-z0-9+=,.@_/-]+", role) for role in readers):
            raise ValueError()
    except (TypeError, ValueError):
        raise ProvisioningError("credential_readers_not_configured") from None
    return writer, sorted(readers)


class CredentialStore:
    def __init__(self, client=None):
        self.client = client or boto3.client("secretsmanager", region_name=region())

    async def call(self, action, **kwargs):
        return await asyncio.to_thread(getattr(self.client, action), **kwargs)

    async def read(self, secret_id):
        try:
            value = await self.call("get_secret_value", SecretId=secret_id)
            return value["SecretString"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            return None

    async def write(self, secret_id, value):
        try:
            await self.call("put_secret_value", SecretId=secret_id, SecretString=value)
        except Exception:
            # A lost PutSecretValue response is not proof the write failed.
            if await self.read(secret_id) != value:
                raise ProvisioningError("credential_storage_unavailable") from None
        if await self.read(secret_id) != value:
            raise ProvisioningError("credential_storage_not_verified")

    async def container(self, project_id, product, *, integration=False):
        access = credential_access()
        if access is None:
            raise ProvisioningError("credential_readers_not_configured")
        writer, readers = access
        name = f"adp/{environment()}/gitlab-automation/project-{project_id}"
        tags = {"Module": "gitlab", "Purpose": "product-automation", "ProductId": product.id, "TenantId": product.tenant_id}
        if integration:
            # A provider credential is separate from the Developer's token and
            # is unavailable to the automation engine. Canonical deployment
            # declares the reader pair; callers cannot choose arbitrary roles.
            try:
                selected = json.loads(os.environ["ADP_GITLAB_NATIVE_CREDENTIAL_READERS"])
                if (
                    not isinstance(selected, list)
                    or len(selected) != 2
                    or len(set(selected)) != 2
                    or writer not in selected
                    or not set(selected) <= set(readers)
                ):
                    raise ValueError()
                readers = sorted(selected)
            except (KeyError, TypeError, ValueError):
                raise ProvisioningError("native_credential_readers_not_configured") from None
            name += "-aws-devops-code-review"
            tags["Integration"] = "aws-devops-code-review"
        try:
            info = await self.call("describe_secret", SecretId=name)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            # Create empty, then install the resource boundary before writing a token.
            await self.call("create_secret", Name=name, Tags=[{"Key": k, "Value": v} for k, v in tags.items()])
            info = await self.call("describe_secret", SecretId=name)
        actual = {item["Key"]: item["Value"] for item in info.get("Tags", [])}
        if any(actual.get(key) != value for key, value in tags.items()):
            raise ProvisioningError("credential_ownership_conflict")
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "secretsmanager:GetSecretValue",
                    "Resource": "*",
                    "Condition": {"ArnNotEquals": {"aws:PrincipalArn": sorted(readers)}},
                },
                {
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": ["secretsmanager:PutSecretValue", "secretsmanager:UpdateSecretVersionStage"],
                    "Resource": "*",
                    "Condition": {"ArnNotEquals": {"aws:PrincipalArn": writer}},
                },
            ],
        }
        await self.call("put_resource_policy", SecretId=info["ARN"], ResourcePolicy=json.dumps(policy), BlockPublicPolicy=True)
        return info["ARN"]


async def verify_token(admin, token, user_id, project_id=None):
    # Do not use __aenter__: repository credentials MUST NOT be administrators.
    client = GitlabAdmin(str(admin.http.base_url).removesuffix("/api/v4/"), token)
    try:
        user = await client.request("GET", "user")
        if user.get("id") != user_id or bool(user.get("is_admin")) != (project_id is None):
            raise ProvisioningError("credential_identity_not_verified")
        if project_id is not None:
            project = await client.request("GET", f"projects/{project_id}")
            if project.get("id") != project_id:
                raise ProvisioningError("credential_project_not_verified")
    finally:
        await client.http.aclose()


async def renew_admin(admin, store, secret_id):
    current = await admin.request("GET", "personal_access_tokens/self")
    if not current.get("expires_at") or not expired_soon(current["expires_at"], 14):
        return
    created = await admin.request(
        "POST",
        f"users/{admin.owner_id}/personal_access_tokens",
        json={
            "name": "ADP Product home reconciler",
            "scopes": ["api"],
            "expires_at": (datetime.now(UTC) + timedelta(days=90)).date().isoformat(),
        },
    )
    await verify_token(admin, created["token"], admin.owner_id)
    await store.write(secret_id, created["token"])


async def repository_credential(admin, store, product, project, existing_binding=None):
    project_id = project["id"]
    arn = await store.container(project_id, product)
    raw = await store.read(arn)
    record = json.loads(raw) if raw else None
    if record is None and existing_binding is not None:
        # Mint a replacement for the already registered bot. Reading an operator-
        # owned secret is unnecessary; existing jobs retain that unmodified token.
        record = {
            "instance": existing_binding.instance,
            "project_id": project_id,
            "product_id": product.id,
            "user_id": existing_binding.agent_user_id,
            "expires_at": "1970-01-01T00:00:00Z",
        }
    if record and (record.get("instance"), record.get("project_id"), record.get("product_id")) != (
        str(admin.http.base_url).removesuffix("/api/v4/"),
        project_id,
        product.id,
    ):
        raise ProvisioningError("credential_ownership_conflict")
    if record:
        user = await admin.request("GET", f"users/{record['user_id']}")
        if user.get("is_admin") or not (user.get("bot") is True or user.get("user_type") == "project_bot"):
            raise ProvisioningError("developer_bot_identity_not_verified")
        if existing_binding and record["user_id"] != existing_binding.agent_user_id:
            raise ProvisioningError("credential_bot_identity_changed")
        if user.get("state") == "blocked":
            await admin.project_bot_scope(record["user_id"], project_id)
            await admin.request("POST", f"users/{record['user_id']}/unblock")
            if (await admin.request("GET", f"users/{record['user_id']}")).get("state") != "active":
                raise ProvisioningError("developer_bot_identity_not_verified")
        # Repair a disabled/re-enabled bot's project membership before testing its
        # credential. Human membership continues to inherit solely from the home.
        # The home reconciler enforces the complete project boundary after all
        # independently owned bots are prepared. Refreshing this bot must not
        # retire a separately authorized provider integration in the meantime.
        await admin.project_member(project_id, record["user_id"], 30)
    token_info = None
    if record and record.get("token_id"):
        token_info = await admin.request("GET", f"personal_access_tokens/{record['token_id']}", missing=True)
        if token_info and token_info.get("user_id") != record["user_id"]:
            raise ProvisioningError("credential_identity_not_verified")
    if record is None or expired_soon(record["expires_at"], 7) or not token_info or token_info.get("revoked") or token_info.get("active") is False:
        expiry = (datetime.now(UTC) + timedelta(days=30)).date().isoformat()
        generation = record.get("token_id", "adopt") if record else "bootstrap"
        token_name = f"adp-auto-{product.id}-{project_id}-{generation}"
        # A create response or secret write may have been lost. Tokens cannot be
        # retrieved later, so revoke only unsaved candidates for this generation.
        # The currently stored token and tokens held by older runs have different
        # names/IDs and are left alive until their normal expiry.
        candidates = (
            await admin.pages("personal_access_tokens", user_id=record["user_id"], state="active")
            if record
            else await admin.pages(f"projects/{project_id}/access_tokens", state="active")
        )
        for candidate in candidates:
            if candidate.get("name") == token_name and candidate["id"] != (record or {}).get("token_id"):
                await admin.request("DELETE", f"personal_access_tokens/{candidate['id']}", missing=True)
        fields = {"name": token_name, "scopes": ["api", "write_repository"], "expires_at": expiry}
        if record is None:
            created = await admin.request("POST", f"projects/{project_id}/access_tokens", json={**fields, "access_level": 30})
        else:
            # Keep the bot ID stable for existing signed agent contexts and MRs.
            created = await admin.request("POST", f"users/{record['user_id']}/personal_access_tokens", json=fields)
        await verify_token(admin, created["token"], created["user_id"], project_id)
        record = {
            **(record or {}),
            "instance": str(admin.http.base_url).removesuffix("/api/v4/"),
            "project_id": project_id,
            "product_id": product.id,
            "access_level": 30,
            "user_id": created["user_id"],
            "token_id": created["id"],
            "token": created["token"],
            "expires_at": expiry + "T00:00:00Z",
        }
    # The public prefix selects a DynamoDB key; only the random suffix authenticates.
    if not record.get("webhook_token"):
        record["webhook_token"] = "adp1." + identity(record["instance"], project_id).replace(":", ".") + "." + secrets.token_urlsafe(32)
    serialized = json.dumps(record, sort_keys=True)
    if raw != serialized:
        await store.write(arn, serialized)
    return arn, record
