"""Fixed, bounded source reads; source credentials never leave the broker."""

import asyncio
import base64
import hashlib
import json
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.vault_routes import get_secrets_manager
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.connector_context_routes import read_context
from src.internal.connector_work_authority import get_connector_work_authorizer
from src.products.models import ProductOperation, ProductSourceBinding
from src.shared.database import get_db
from src.shared.models.vault import ChannelTenantMap, UserCredential

SITE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.atlassian\.net\Z")
NATIVE_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
MAX_RESPONSE = 8 * 1024 * 1024
router = APIRouter(prefix="/internal/v1/connector-contexts", tags=["collection-broker"], dependencies=[Depends(verify_internal_or_irsa)])


async def jira_auth(credential, secrets):
    if credential is None or (credential.provider or credential.service) != "jira" or credential.credential_type != "basic_auth":
        raise HTTPException(409, detail={"code": "unsupported_jira_credential"})
    try:
        secret = json.loads(await asyncio.to_thread(secrets.get_secret, credential.secret_arn))
        site, email, token = secret["url"], secret["email"], secret["token"]
        if not SITE.fullmatch(site) or not isinstance(email, str) or not email or not isinstance(token, str) or not token:
            raise ValueError()
    except Exception:
        raise HTTPException(409, detail={"code": "jira_credential_unavailable"}) from None
    return site, httpx.BasicAuth(email, token)


async def bounded_read(client, url, **kwargs):
    try:
        async with client.stream("GET", url, **kwargs) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE:
                    raise ValueError()
                data.extend(chunk)
            return bytes(data), response.headers
    except (httpx.HTTPError, ValueError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None


async def jira_boards(credential, secrets, *, page=1, limit=100, board_id=None, client=None):
    site, auth = await jira_auth(credential, secrets)
    if board_id is not None and not NATIVE_ID.fullmatch(board_id):
        raise HTTPException(422, detail={"code": "invalid_source"})
    path = "/rest/agile/1.0/board" + ("/" + board_id if board_id else "")
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False)
    try:
        payload, _ = await bounded_read(
            client, site + path, auth=auth, params={} if board_id else {"startAt": (page - 1) * limit, "maxResults": limit}
        )
        result = json.loads(payload)
        if board_id:
            if str(result.get("id")) != board_id:
                raise ValueError()
            rows, complete = [result], True
        else:
            rows, complete = result["values"], result["isLast"]
            if not isinstance(rows, list) or len(rows) > limit or type(complete) is not bool or result["startAt"] != (page - 1) * limit:
                raise ValueError()
            if not complete and len(rows) != limit:
                raise ValueError()
        resources = []
        for row in rows:
            native_id = str(row.get("id"))
            if not NATIVE_ID.fullmatch(native_id) or not isinstance(row.get("name"), str):
                raise ValueError()
            resources.append(
                {
                    "kind": "tracker",
                    "namespace": site,
                    "native_id": native_id,
                    "name": row["name"],
                    "source_revision": hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                }
            )
        return resources, None if complete else str(page + 1), "complete" if complete else "partial"
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def provider_page(binding, connection, secrets, kind, page, limit, *, client=None, github_client=None):
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False)
    close_github = False
    try:
        if not NATIVE_ID.fullmatch(binding.native_id) or not 1 <= page <= 5 or not 1 <= limit <= 100:
            raise ValueError()
        if binding.provider == "github" and isinstance(connection, ChannelTenantMap):
            from src.admin.connections.github_client import GitHubAppClient
            from src.admin.connections.service import _get_github_app_credentials

            if github_client is None:
                app_id, private_key = _get_github_app_credentials()
                if not app_id or not private_key:
                    raise ValueError()
                github_client = GitHubAppClient(app_id, private_key)
                close_github = True
            repository = await github_client.get_installation_repository(int(connection.installation_id), int(binding.native_id))
            if str(repository.get("id")) != binding.native_id or str((repository.get("owner") or {}).get("id")) != binding.namespace:
                raise ValueError()
            token = await github_client.get_installation_token(int(connection.installation_id))
            if not token:
                raise ValueError()
            suffix = {"repository": "", "issue": "/issues", "pull_request": "/pulls"}.get(kind)
            if suffix is None or kind == "repository" and page != 1:
                raise ValueError()
            payload, headers = await bounded_read(
                client,
                "https://api.github.com/repositories/" + binding.native_id + suffix,
                headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
                params={} if kind == "repository" else {"state": "all", "per_page": limit, "page": page},
            )
            complete = kind == "repository" or 'rel="next"' not in headers.get("link", "")
            private = repository.get("private")
            if type(private) is not bool:
                raise ValueError()
            current = await github_client.get_installation_repository(int(connection.installation_id), int(binding.native_id))
            if (
                str(current.get("id")) != binding.native_id
                or str((current.get("owner") or {}).get("id")) != binding.namespace
                or current.get("private") is not private
            ):
                raise ValueError()
        elif binding.provider == "jira" and isinstance(connection, UserCredential):
            site, auth = await jira_auth(connection, secrets)
            if binding.namespace != site or kind not in ("board", "issue") or kind == "board" and page != 1:
                raise ValueError()
            suffix = "/issue" if kind == "issue" else ""
            payload, _ = await bounded_read(
                client,
                site + "/rest/agile/1.0/board/" + binding.native_id + suffix,
                auth=auth,
                params={"startAt": (page - 1) * limit, "maxResults": limit, "fields": "summary,status,created,updated,security,project"}
                if suffix
                else {},
            )
            result = json.loads(payload)
            complete = kind == "board"
            if suffix:
                if (
                    type(result["total"]) is not int
                    or result["total"] < 0
                    or result["startAt"] != (page - 1) * limit
                    or not isinstance(result["issues"], list)
                    or len(result["issues"]) > limit
                    or result["startAt"] + len(result["issues"]) > result["total"]
                ):
                    raise ValueError()
                complete = result["startAt"] + len(result["issues"]) >= result["total"]
                if not complete and len(result["issues"]) != limit:
                    raise ValueError()
            private = False
        else:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": private}
    except (ValueError, KeyError, TypeError, httpx.HTTPError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()
        if close_github:
            await github_client.aclose()


@router.get("/{handle}/page")
async def read_page(
    handle: str,
    request: Request,
    response: Response,
    kind: str = Query(pattern=r"^(repository|board|issue|pull_request)$"),
    page: int = Query(ge=1, le=5),
    limit: int = Query(ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    secrets=Depends(get_secrets_manager),
):
    authorizer = get_connector_work_authorizer(db)
    before = await read_context(handle, request, response, db, authorizer)
    operation = await db.scalar(
        select(ProductOperation)
        .where(ProductOperation.tenant_id == before["tenant_id"], ProductOperation.id == before["operation_id"])
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    job = await db.get(ProductOperation, (before["tenant_id"], operation.request.get("job_id")), populate_existing=True) if operation else None
    if (
        job is None
        or job.state != "running"
        or limit != job.request["page_size"]
        or operation.request.get("read_count", 0) >= job.request["page_limit"]
    ):
        raise HTTPException(409, detail={"code": "collection_page_bound"})
    operation.request = {**operation.request, "read_count": operation.request.get("read_count", 0) + 1}
    await db.commit()
    binding = await db.get(ProductSourceBinding, (before["tenant_id"], before["binding_id"]), populate_existing=True)
    connection = await db.get(
        ChannelTenantMap if binding.installation_id else UserCredential, binding.installation_id or binding.credential_id, populate_existing=True
    )
    result = await provider_page(binding, connection, secrets, kind, page, limit)
    db.expire_all()
    after = await read_context(handle, request, response, db, authorizer)
    if before != after:
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    response.headers["Cache-Control"] = "no-store"
    return result
