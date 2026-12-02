"""Fixed, bounded source reads; source credentials never leave the broker."""

import asyncio
import base64
import hashlib
import json
import re
import time
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.atlassian_system_routes import adapter_read, current_system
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


async def bounded_read(client, url, *, actions=False, **kwargs):
    try:
        async with client.stream("GET", url, **kwargs) as response:
            if actions and response.status_code == 403:
                error_body = bytearray()
                async for chunk in response.aiter_bytes():
                    error_body.extend(chunk[: max(0, 4096 - len(error_body))])
                    if len(error_body) >= 4096:
                        break
                if response.headers.get("x-ratelimit-remaining") == "0" or b"secondary rate limit" in error_body.lower():
                    code = "source_retryable"
                else:
                    code = "actions_permission_missing" if b"Resource not accessible by integration" in error_body else "source_read_unavailable"
                raise HTTPException(409, detail={"code": code})
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE:
                    raise ValueError()
                data.extend(chunk)
            return bytes(data), response.headers
    except httpx.HTTPStatusError as error:
        if actions and (error.response.status_code == 429 or error.response.status_code >= 500):
            raise HTTPException(409, detail={"code": "source_retryable"}) from None
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    except httpx.RequestError:
        raise HTTPException(409, detail={"code": "source_retryable" if actions else "source_read_unavailable"}) from None
    except ValueError:
        raise HTTPException(409, detail={"code": "collection_incomplete" if actions else "source_read_unavailable"}) from None


def validate_story_issues(payload, provider, source_id, limit):
    rows = json.loads(payload)
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError()
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] < 1 or row["id"] in seen:
            raise ValueError()
        seen.add(row["id"])
        if provider == "gitlab":
            if row.get("project_id") != int(source_id) or type(row.get("iid")) is not int or row["iid"] < 1:
                raise ValueError()
        elif type(row.get("number")) is not int or row["number"] < 1:
            raise ValueError()
    return payload


def story_native_rows(payload, limit):
    text = payload.decode("utf-8")
    decoder = json.JSONDecoder()
    offset = len(text) - len(text.lstrip())
    if text[offset : offset + 1] != "[":
        raise ValueError()
    offset += 1
    rows = []
    just_saw_comma = False
    while True:
        offset += len(text[offset:]) - len(text[offset:].lstrip())
        if text[offset : offset + 1] == "]":
            if just_saw_comma or text[offset + 1 :].strip():
                raise ValueError()
            return rows
        if len(rows) >= limit:
            raise ValueError()
        start = offset
        row, offset = decoder.raw_decode(text, offset)
        if not isinstance(row, dict):
            raise ValueError()
        rows.append((row, text[start:offset].encode("utf-8")))
        just_saw_comma = False
        offset += len(text[offset:]) - len(text[offset:].lstrip())
        if text[offset : offset + 1] == "]":
            continue
        if text[offset : offset + 1] != ",":
            raise ValueError()
        offset += 1
        just_saw_comma = True


async def story_linked_page(client, base, headers, provider, source_id, kind, page, limit, parent_id, parent_number, story_id, story_number):
    if (
        kind not in ("story_event", "story_merge", "story_review", "story_note")
        or provider == "github"
        and kind == "story_note"
        or provider == "gitlab"
        and kind == "story_review"
        or not all(isinstance(value, str) and NATIVE_ID.fullmatch(value) for value in (parent_id, parent_number, story_id, story_number))
        or kind in ("story_event", "story_merge")
        and (parent_id, parent_number) != (story_id, story_number)
    ):
        raise ValueError()
    calls, total_bytes = 0, 0

    async def read(path, params=None):
        nonlocal calls, total_bytes
        calls += 1
        if calls > 18:
            raise ValueError()
        payload, paging = await bounded_read(client, base + path, headers=headers, params=params or {})
        total_bytes += len(payload)
        if total_bytes > 64 * 1024 * 1024:
            raise ValueError()
        return payload, paging

    issue, _ = await read("/issues/" + story_number)
    issue = json.loads(issue)
    if (
        not isinstance(issue, dict)
        or issue.get("id") != int(story_id)
        or issue.get("number" if provider == "github" else "iid") != int(story_number)
        or provider == "github"
        and "pull_request" in issue
        or provider == "gitlab"
        and issue.get("project_id") != int(source_id)
    ):
        raise ValueError()
    params = {"per_page": limit, "page": page}
    if provider == "github":
        timeline, timeline_paging = await read(
            "/issues/" + story_number + "/timeline", {"per_page": 100, "page": page if kind == "story_event" else 1}
        )
        timeline_rows = story_native_rows(timeline, 100)
        linked = {
            row["source"]["issue"]["number"]
            for row, _ in timeline_rows
            if row.get("event") == "cross-referenced"
            and isinstance(row.get("source"), dict)
            and isinstance(row["source"].get("issue"), dict)
            and isinstance(row["source"]["issue"].get("pull_request"), dict)
            and (row["source"]["issue"].get("repository") or {}).get("id") == int(source_id)
            and type(row["source"]["issue"].get("number")) is int
        }
        if kind == "story_event":
            rows = [raw for row, raw in timeline_rows if row.get("event") in ("closed", "reopened")]
            complete = 'rel="next"' not in timeline_paging.get("link", "")
        elif kind == "story_merge":
            if page != 1 or 'rel="next"' in timeline_paging.get("link", "") or len(linked) > 15:
                raise ValueError()
            rows = []
            for number in sorted(linked):
                detail, _ = await read("/pulls/" + str(number))
                row = json.loads(detail)
                if row.get("number") != number or (row.get("base") or {}).get("repo", {}).get("id") != int(source_id):
                    raise ValueError()
                rows.append(detail)
            complete = True
        else:
            if 'rel="next"' in timeline_paging.get("link", ""):
                raise ValueError()
            detail, _ = await read("/pulls/" + parent_number)
            row = json.loads(detail)
            if (
                row.get("id") != int(parent_id)
                or row.get("number") != int(parent_number)
                or int(parent_number) not in linked
                or (row.get("base") or {}).get("repo", {}).get("id") != int(source_id)
            ):
                raise ValueError()
            payload, paging = await read("/pulls/" + parent_number + "/reviews", params)
            rows = [raw for _, raw in story_native_rows(payload, limit)]
            complete = 'rel="next"' not in paging.get("link", "")
    else:
        related, related_paging = await read("/issues/" + story_number + "/related_merge_requests", {"per_page": 100, "page": 1})
        related_rows = story_native_rows(related, 100)
        if related_paging.get("x-next-page") != "":
            raise ValueError()
        linked = {(row.get("id"), row.get("iid")) for row, _ in related_rows if row.get("project_id") == int(source_id)}
        if kind == "story_event":
            payload, paging = await read("/issues/" + story_number + "/resource_state_events", params)
            rows = [raw for _, raw in story_native_rows(payload, limit)]
        elif kind == "story_merge":
            if page != 1 or len(related_rows) > limit or len(related_rows) > 16:
                raise ValueError()
            rows = []
            for summary, _ in related_rows:
                number = summary.get("iid")
                if summary.get("project_id") != int(source_id) or type(number) is not int or number < 1:
                    raise ValueError()
                detail, _ = await read("/merge_requests/" + str(number))
                row = json.loads(detail)
                if row.get("id") != summary.get("id") or row.get("iid") != number or row.get("project_id") != int(source_id):
                    raise ValueError()
                rows.append(detail)
            paging = {"x-page": "1", "x-per-page": str(limit), "x-next-page": ""}
        else:
            if (int(parent_id), int(parent_number)) not in linked:
                raise ValueError()
            detail, _ = await read("/merge_requests/" + parent_number)
            row = json.loads(detail)
            if row.get("id") != int(parent_id) or row.get("project_id") != int(source_id) or row.get("iid") != int(parent_number):
                raise ValueError()
            payload, paging = await read("/merge_requests/" + parent_number + "/notes", params)
            rows = [raw for _, raw in story_native_rows(payload, limit)]
        if paging.get("x-page") != str(page) or paging.get("x-per-page") != str(limit) or paging.get("x-next-page") not in ("", str(page + 1)):
            raise ValueError()
        complete = not paging["x-next-page"]
    if len(rows) > limit or not complete and len(rows) != limit:
        raise ValueError()
    payload = b'{"parent_id":' + json.dumps(parent_id).encode() + b',"records":[' + b",".join(rows) + b"]}"
    if len(payload) > MAX_RESPONSE:
        raise ValueError()
    return payload, complete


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
            if not NATIVE_ID.fullmatch(native_id) or not isinstance(row.get("name"), str) or not row["name"].strip():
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


async def shared_jira_page(db, binding, credential, product_id, page, kind, limit, page_token):
    desired = binding.desired if isinstance(binding.desired, dict) else {}
    board_id = desired.get("board_id")
    board_type = desired.get("board_type")
    project_id = desired.get("jira_project_id")
    project_key = desired.get("jira_project_key")
    if (
        db is None
        or not product_id
        or kind not in ("board", "issue")
        or kind == "board"
        and page != 1
        or kind == "issue"
        and (page == 1 and page_token is not None or page > 1 and not page_token)
        or binding.provider != "atlassian-mcp"
        or binding.kind != "tracker"
        or type(board_id) is not int
        or not 0 < board_id <= (1 << 63) - 1
        or not isinstance(board_type, str)
        or not board_type
        or not isinstance(project_id, str)
        or not NATIVE_ID.fullmatch(project_id)
        or not isinstance(project_key, str)
        or not re.fullmatch(r"[A-Z][A-Z0-9_]*", project_key)
        or binding.native_id != f"{project_id}:{board_id}"
        or desired.get("share_with_product") is not True
        or desired.get("product_id") != product_id
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    try:
        _, system = await current_system(db, credential.id, binding.tenant_id, product_id, lock=True)
        revision = system.revision
        site_id = system.site_id
        method = system.connection_method or "service_account"
        capability = {
            "service_account": {"board": "getJiraBoardConfig", "issue": "getJiraBoardIssueData"},
            "forge_app": {"board": "jira:board", "issue": "jira:issues"},
        }.get(method, {}).get(kind)
        if capability is None or site_id != binding.namespace or capability not in (system.schemas or {}):
            raise ValueError()
        if kind == "board":
            result = await adapter_read(system, "board", {"boardId": board_id}, timeout=20)
            data = result.get("data") if isinstance(result, dict) else None
            location = data.get("location") if isinstance(data, dict) else None
            if (
                not isinstance(result, dict)
                or result.get("upstream_tool") != capability
                or not isinstance(data, dict)
                or str(data.get("id")) != str(board_id)
                or data.get("type") != board_type
                or not isinstance(data.get("name"), str)
                or not data["name"].strip()
                or not isinstance(location, dict)
                or type(location.get("projectId")) not in (int, str)
                or str(location["projectId"]) != project_id
                or location.get("projectKey") != project_key
            ):
                raise ValueError()
            next_token = None
        else:
            arguments = {
                "jql": f"project IN ({project_id}) ORDER BY Rank ASC",
                "boardId": board_id,
                "dataset": "all",
                "maxResults": limit,
                "searchResultMode": "issues",
                "view": "evidence",
                "fields": ["summary", "status", "created", "updated", "security", "project"],
            }
            if page_token is not None:
                arguments["nextPageToken"] = page_token
            result = await adapter_read(system, "issues", arguments, timeout=20)
            data = result.get("data") if isinstance(result, dict) else None
            issues = data.get("issues") if isinstance(data, dict) else None
            next_token = data.get("nextPageToken") if isinstance(data, dict) else None
            if (
                not isinstance(result, dict)
                or result.get("upstream_tool") != capability
                or not isinstance(issues, list)
                or len(issues) > limit
                or next_token is not None
                and not issues
                or "isLast" in data
                and type(data["isLast"]) is not bool
                or any(
                    not isinstance(issue, dict)
                    or not NATIVE_ID.fullmatch(str(issue.get("id")))
                    or not isinstance(issue.get("fields"), dict)
                    or not isinstance(issue["fields"].get("project"), dict)
                    or str(issue["fields"]["project"].get("id")) != project_id
                    or issue["fields"]["project"].get("key", project_key) != project_key
                    for issue in issues
                )
                or next_token is not None
                and (not isinstance(next_token, str) or not next_token or len(next_token) > 2048 or next_token == page_token)
                or next_token is None
                and data.get("isLast") is not True
                or data.get("isLast") is True
                and next_token is not None
            ):
                raise ValueError()
            data = {"issues": issues}
        payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > MAX_RESPONSE:
            raise ValueError()
        db.expire_all()
        _, current = await current_system(db, credential.id, binding.tenant_id, product_id, lock=True)
        if (
            current.revision != revision
            or current.site_id != site_id
            or (current.connection_method or "service_account") != method
            or capability not in (current.schemas or {})
        ):
            raise ValueError()
    except (HTTPException, ValueError, TypeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    page_result = {"payload": base64.b64encode(payload).decode(), "complete": next_token is None, "private": False}
    if kind == "issue":
        page_result.update(next_token=next_token, connection_revision=revision)
    return page_result


async def sonar_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.expanded_provider import material

    if (
        kind not in ("project", "issue")
        or kind == "project"
        and page != 1
        or not isinstance(binding.native_id, str)
        or not 1 <= len(binding.native_id) <= 255
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        path = "components/show" if kind == "project" else "issues/search"
        params = (
            {"component": binding.native_id}
            if kind == "project"
            else {
                "componentKeys": binding.native_id,
                "p": page,
                "ps": limit,
            }
        )
        payload, _ = await bounded_read(client, base + "/" + path, params=params, headers={"Authorization": "Bearer " + token})
        result = json.loads(payload)
        if kind == "project":
            if result["component"]["key"] != binding.native_id:
                raise ValueError()
            complete = True
        else:
            paging = result["paging"]
            issues = result["issues"]
            total = paging["total"]
            if (
                type(total) is not int
                or total < 0
                or total > 5 * limit
                or paging["pageIndex"] != page
                or paging["pageSize"] != limit
                or not isinstance(issues, list)
                or len(issues) > limit
                or (page - 1) * limit + len(issues) > total
                or len(issues) != min(limit, max(0, total - (page - 1) * limit))
                or any(
                    not isinstance(issue, dict)
                    or issue.get("project") != binding.native_id
                    or not isinstance(issue.get("key"), str)
                    or not issue["key"]
                    for issue in issues
                )
                or len({issue["key"] for issue in issues}) != len(issues)
            ):
                raise ValueError()
            complete = page * limit >= total
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": False}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def argo_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.expanded_provider import material

    project, separator, namespace = (binding.namespace if isinstance(binding.namespace, str) else "").partition("/")
    if (
        kind not in ("application", "sync_operation")
        or page != 1
        or not project
        or not separator
        or not namespace
        or not isinstance(binding.native_id, str)
        or not 1 <= len(binding.native_id) <= 255
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        payload, _ = await bounded_read(
            client,
            base + "/applications/" + quote(binding.native_id, safe=""),
            params={"project": project, "appNamespace": namespace, "refresh": "false"},
            headers={"Authorization": "Bearer " + token},
        )
        data = json.loads(payload)
        if data["metadata"]["name"] != binding.native_id or data["metadata"]["namespace"] != namespace or data["spec"]["project"] != project:
            raise ValueError()
        if kind == "sync_operation":
            history = data["status"].get("history", [])
            current = data["status"].get("operationState")
            if (
                not isinstance(history, list)
                or any(not isinstance(entry, dict) for entry in history)
                or (current is not None and not isinstance(current, dict))
                or len(history) + (current is not None) > limit
            ):
                raise ValueError()
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": True, "private": False}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def slack_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.expanded_provider import material

    if (
        kind not in ("channel", "channel_message")
        or page != 1
        or not isinstance(binding.native_id, str)
        or not re.fullmatch(r"[CG][A-Z0-9]{1,127}", binding.native_id)
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        headers = {"Authorization": "Bearer " + token}
        selected, _ = await bounded_read(client, base + "/conversations.info", params={"channel": binding.native_id}, headers=headers)
        identity = json.loads(selected)
        channel = identity["channel"]
        if (
            identity["ok"] is not True
            or channel["id"] != binding.native_id
            or not (channel.get("is_channel") or channel.get("is_group"))
            or channel.get("is_im")
            or channel.get("is_mpim")
            or (channel.get("context_team_id") or "/") != binding.namespace
        ):
            raise ValueError()
        payload = selected
        if kind == "channel_message":
            payload, _ = await bounded_read(
                client,
                base + "/conversations.history",
                params={"channel": binding.native_id, "limit": limit},
                headers=headers,
            )
            history = json.loads(payload)
            messages = history["messages"]
            metadata = history["response_metadata"]
            if (
                history["ok"] is not True
                or not isinstance(messages, list)
                or len(messages) > limit
                or any(not isinstance(message, dict) or not isinstance(message.get("ts"), str) for message in messages)
                or type(history["has_more"]) is not bool
                or history["has_more"]
                or not isinstance(metadata, dict)
                or metadata.get("next_cursor") not in (None, "")
            ):
                raise ValueError()
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": True, "private": False}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def pagerduty_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.expanded_provider import material

    if (
        kind not in ("service", "incident")
        or kind == "service"
        and page != 1
        or binding.namespace != "/"
        or not isinstance(binding.native_id, str)
        or not 1 <= len(binding.native_id) <= 255
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        headers = {"Authorization": "Token token=" + token, "Accept": "application/vnd.pagerduty+json;version=2"}
        selected, _ = await bounded_read(client, base + "/services/" + quote(binding.native_id, safe=""), headers=headers)
        service = json.loads(selected)["service"]
        if service["id"] != binding.native_id:
            raise ValueError()
        payload, complete = selected, True
        if kind == "incident":
            offset = (page - 1) * limit
            payload, _ = await bounded_read(
                client,
                base + "/incidents",
                headers=headers,
                params={
                    "service_ids[]": binding.native_id,
                    "date_range": "all",
                    "sort_by": "created_at:desc",
                    "offset": offset,
                    "limit": limit,
                    "total": "true",
                },
            )
            response = json.loads(payload)
            incidents = response["incidents"]
            total = response["total"]
            if (
                type(total) is not int
                or total < 0
                or total > 5 * limit
                or response["offset"] != offset
                or not isinstance(incidents, list)
                or len(incidents) > limit
                or len(incidents) != min(limit, max(0, total - offset))
                or type(response["more"]) is not bool
                or response["more"] != (offset + len(incidents) < total)
                or any(not isinstance(item, dict) or item["service"]["id"] != binding.native_id for item in incidents)
            ):
                raise ValueError()
            complete = not response["more"]
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": False}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def jenkins_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.jenkins import jenkins_credential, job_path, selection

    if (
        kind not in ("job", "build")
        or kind == "job"
        and page != 1
        or not selection(binding.namespace, binding.native_id)
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        endpoint, auth, version = await jenkins_credential(credential, secrets, expected_version=binding.observed["credential_version"])
        target = endpoint + "/" + job_path(binding.native_id) + "/api/json"
        selected, _ = await bounded_read(client, target, auth=auth, params={"tree": "fullName,name,_class"})
        identity = json.loads(selected)
        if (
            len(selected) > 1024 * 1024
            or identity["fullName"] != binding.native_id
            or identity["name"] != binding.native_id.rsplit("/", 1)[-1]
            or identity["_class"] not in ("hudson.model.FreeStyleProject", "org.jenkinsci.plugins.workflow.job.WorkflowJob")
        ):
            raise ValueError()
        payload, complete = selected, True
        if kind == "build":
            offset = (page - 1) * limit
            tree = (
                "fullName,name,_class,allBuilds[timestamp,number,duration,building,estimatedDuration,fullDisplayName,result,"
                "actions[lastBuiltRevision[SHA1,branch[name]],remoteUrls,mercurialRevisionNumber,causes[*]],"
                f"changeSet[kind,revisions[revision]]]{{{offset},{offset + limit}}}"
            )
            payload, _ = await bounded_read(client, target, auth=auth, params={"tree": tree})
            result = json.loads(payload)
            builds = result["allBuilds"]
            if (
                result["fullName"] != binding.native_id
                or result["name"] != identity["name"]
                or result["_class"] != identity["_class"]
                or not isinstance(builds, list)
                or len(builds) > limit
                or any(not isinstance(build, dict) or type(build.get("number")) is not int or build["number"] < 1 for build in builds)
                or len({build["number"] for build in builds}) != len(builds)
            ):
                raise ValueError()
            complete = len(builds) < limit
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": False}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def gitlab_collection_page(binding, credential, secrets, kind, page, limit, *, client=None, parent=None, window=None, deployment_id=None):
    from src.product_onboarding.expanded_provider import material

    if (
        kind
        not in (
            "project",
            "pipeline",
            "pipeline_detail",
            "deployment",
            "deployment_detail",
            "story_issue",
            "story_event",
            "story_merge",
            "story_note",
        )
        or kind == "project"
        and page != 1
        or kind == "pipeline_detail"
        and limit > 10
        or kind == "deployment_detail"
        and (page != 1 or not NATIVE_ID.fullmatch(deployment_id or ""))
        or kind != "deployment_detail"
        and deployment_id is not None
        or not isinstance(binding.native_id, str)
        or not NATIVE_ID.fullmatch(binding.native_id)
        or not isinstance(binding.namespace, str)
        or not re.fullmatch(r"(?:user:)?[1-9][0-9]{0,19}", binding.namespace)
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        headers = {"PRIVATE-TOKEN": token}
        if binding.namespace.startswith("user:"):
            user_bytes, _ = await bounded_read(client, base + "/user", headers=headers)
            if str(json.loads(user_bytes)["id"]) != binding.namespace[5:]:
                raise ValueError()
        selected, _ = await bounded_read(client, base + "/projects/" + binding.native_id, headers=headers)
        project = json.loads(selected)
        namespace = project["namespace"]
        if binding.namespace.startswith("user:"):
            in_scope = namespace["kind"] == "user" and str(project["owner"]["id"]) == binding.namespace[5:]
        else:
            in_scope = namespace["kind"] == "group" and str(namespace["id"]) == binding.namespace
        if str(project["id"]) != binding.native_id or not in_scope or project.get("visibility") not in ("public", "internal", "private"):
            raise ValueError()
        payload, complete = selected, True
        if kind == "deployment_detail":
            payload, _ = await bounded_read(client, base + "/projects/" + binding.native_id + "/deployments/" + deployment_id, headers=headers)
            detail = json.loads(payload)
            if (
                not isinstance(detail, dict)
                or type(detail.get("id")) is not int
                or detail["id"] != int(deployment_id)
                or "project_id" in detail
                and detail["project_id"] != int(binding.native_id)
            ):
                raise ValueError()
        if kind == "deployment":
            payload, paging = await bounded_read(
                client,
                base + "/projects/" + binding.native_id + "/deployments",
                headers=headers,
                params={"page": page, "per_page": limit},
            )
            deployments = json.loads(payload)
            next_page = paging.get("x-next-page")
            if (
                not isinstance(deployments, list)
                or len(deployments) > limit
                or paging.get("x-page") != str(page)
                or paging.get("x-per-page") != str(limit)
                or next_page not in ("", str(page + 1))
                or next_page
                and len(deployments) != limit
                or any(
                    not isinstance(item, dict)
                    or type(item.get("id")) is not int
                    or item["id"] < 1
                    or "project_id" in item
                    and item["project_id"] != int(binding.native_id)
                    for item in deployments
                )
                or len({item["id"] for item in deployments}) != len(deployments)
            ):
                raise ValueError()
            complete = not next_page
        if kind in ("story_event", "story_merge", "story_note"):
            payload, complete = await story_linked_page(
                client, base + "/projects/" + binding.native_id, headers, "gitlab", binding.native_id, kind, page, limit, *parent
            )
        if kind == "story_issue":
            params = {"page": page, "per_page": limit, "scope": "all", "order_by": "updated_at", "sort": "asc"}
            if window:
                params.update(updated_after=window["cutoff"], updated_before=window["until"])
            payload, paging = await bounded_read(
                client,
                base + "/projects/" + binding.native_id + "/issues",
                headers=headers,
                params=params,
            )
            next_page = paging.get("x-next-page")
            rows = json.loads(payload)
            if (
                not isinstance(rows, list)
                or paging.get("x-page") != str(page)
                or paging.get("x-per-page") != str(limit)
                or next_page not in ("", str(page + 1))
                or next_page
                and len(rows) != limit
            ):
                raise ValueError()
            payload = validate_story_issues(payload, "gitlab", binding.native_id, limit)
            complete = not next_page
        if kind in ("pipeline", "pipeline_detail"):
            params = {"page": page, "per_page": limit, "scope": "all"}
            if kind == "pipeline_detail" and window:
                # Filter before offset pagination so newer runs cannot shift a
                # saved continuation. Keep pre-cutoff rows for reconciliation.
                params["updated_before"] = window["until"]
            payload, paging = await bounded_read(
                client,
                base + "/projects/" + binding.native_id + "/pipelines",
                headers=headers,
                params=params,
            )
            pipelines = json.loads(payload)
            next_page = paging.get("x-next-page")
            if (
                not isinstance(pipelines, list)
                or len(pipelines) > limit
                or paging.get("x-page") != str(page)
                or paging.get("x-per-page") != str(limit)
                or next_page not in ("", str(page + 1))
                or next_page
                and len(pipelines) != limit
                or any(
                    not isinstance(item, dict)
                    or type(item.get("id")) is not int
                    or item["id"] < 1
                    or item.get("project_id") != int(binding.native_id)
                    for item in pipelines
                )
                or len({item["id"] for item in pipelines}) != len(pipelines)
            ):
                raise ValueError()
            complete = not next_page
            if kind == "pipeline_detail":
                if any(
                    len(str(item["id"])) > 19 or not isinstance(item.get("sha"), str) or not isinstance(item.get("status"), str) or not item["status"]
                    for item in pipelines
                ):
                    raise ValueError()
                details = bytearray(b"[")
                for summary in pipelines:
                    native, _ = await bounded_read(
                        client,
                        base + "/projects/" + binding.native_id + "/pipelines/" + str(summary["id"]),
                        headers=headers,
                        params={"with_stats": "true"},
                    )
                    detail = json.loads(native)
                    if (
                        not isinstance(detail, dict)
                        or detail.get("id") != summary["id"]
                        or detail.get("project_id") != int(binding.native_id)
                        or detail.get("sha") != summary.get("sha")
                        or detail.get("status") != summary.get("status")
                        or len(details) + len(native) + 2 > MAX_RESPONSE
                    ):
                        raise ValueError()
                    if len(details) > 1:
                        details.extend(b",")
                    details.extend(native)
                details.extend(b"]")
                payload = bytes(details)
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        result = {
            "payload": base64.b64encode(payload).decode(),
            "complete": complete,
            "private": project["visibility"] != "public" and not kind.startswith("story_"),
        }
        if kind in ("deployment", "deployment_detail"):
            result["source_native_id"] = binding.native_id
        return result
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def native_gitlab_collection_page(binding, connection, kind, page, limit, *, parent=None, window=None, deployment_id=None):
    from src.gitlab.managed_source import ManagedGitlabConnection, native_oauth, response_json, validate_repository

    if (
        not isinstance(connection, ManagedGitlabConnection)
        or binding.provider != "gitlab"
        or binding.kind != "repository"
        or binding.managed_gitlab_product_id != connection.id
        or binding.tenant_id != connection.org_id
        or binding.namespace != str(connection.group_id)
        or not isinstance(binding.native_id, str)
        or not NATIVE_ID.fullmatch(binding.native_id)
        or kind
        not in (
            "repository",
            "pipeline",
            "pipeline_detail",
            "deployment",
            "deployment_detail",
            "story_issue",
            "story_event",
            "story_merge",
            "story_note",
        )
        or kind == "repository"
        and page != 1
        or kind == "pipeline_detail"
        and limit > 10
        or kind == "deployment_detail"
        and (page != 1 or not NATIVE_ID.fullmatch(deployment_id or ""))
        or kind != "deployment_detail"
        and deployment_id is not None
        or not 1 <= page <= 10000
        or not 1 <= limit <= 100
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    base = connection.instance_url + "/api/v4/projects/" + binding.native_id

    async def repository(client, headers):
        row, _ = await response_json(client, "GET", base, headers=headers)
        validate_repository(connection, row)
        if str(row["id"]) != binding.native_id or row.get("visibility") not in ("public", "internal", "private"):
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        return row

    async with native_oauth(connection) as (client, headers):
        selected = await repository(client, headers)
        complete = True
        data = selected
        linked_payload = None
        if kind in ("story_event", "story_merge", "story_note"):
            linked_payload, complete = await story_linked_page(client, base, headers, "gitlab", binding.native_id, kind, page, limit, *parent)
        elif kind == "deployment_detail":
            linked_payload, _ = await bounded_read(client, base + "/deployments/" + deployment_id, headers=headers)
            data = json.loads(linked_payload)
            if (
                not isinstance(data, dict)
                or type(data.get("id")) is not int
                or data["id"] != int(deployment_id)
                or "project_id" in data
                and data["project_id"] != int(binding.native_id)
            ):
                raise HTTPException(409, detail={"code": "source_read_unavailable"})
        elif kind != "repository":
            suffix = "/issues" if kind == "story_issue" else "/deployments" if kind == "deployment" else "/pipelines"
            params = {"page": page, "per_page": limit}
            if kind == "pipeline_detail" and window:
                # Match the collector's saved upper bound before pagination.
                params["updated_before"] = window["until"]
            if kind == "story_issue":
                params.update(scope="all", order_by="updated_at", sort="asc")
                if window:
                    params.update(updated_after=window["cutoff"], updated_before=window["until"])
            if kind in ("story_issue", "deployment"):
                linked_payload, response_headers = await bounded_read(client, base + suffix, headers=headers, params=params)
                rows = json.loads(linked_payload)
                paging = {name: response_headers.get_list(name) for name in ("X-Next-Page", "X-Page", "X-Per-Page") if name in response_headers}
            else:
                rows, paging = await response_json(client, "GET", base + suffix, headers=headers, params=params)
            next_page = paging.get("X-Next-Page", [None])[0]
            if (
                not isinstance(rows, list)
                or len(rows) > limit
                or paging.get("X-Page") != [str(page)]
                or paging.get("X-Per-Page") != [str(limit)]
                or next_page not in ("", str(page + 1))
                or next_page
                and len(rows) != limit
                or any(
                    not isinstance(row, dict)
                    or type(row.get("id")) is not int
                    or row["id"] < 1
                    or (kind != "deployment" or "project_id" in row)
                    and row.get("project_id") != int(binding.native_id)
                    for row in rows
                )
                or len({row["id"] for row in rows}) != len(rows)
                or kind == "story_issue"
                and any(type(row.get("iid")) is not int or row["iid"] < 1 for row in rows)
            ):
                raise HTTPException(409, detail={"code": "source_read_unavailable"})
            complete = not next_page
            data = rows
            if kind == "pipeline_detail":
                data = []
                for row in rows:
                    if len(str(row["id"])) > 19 or not isinstance(row.get("sha"), str) or not isinstance(row.get("status"), str):
                        raise HTTPException(409, detail={"code": "source_read_unavailable"})
                    detail, _ = await response_json(
                        client, "GET", base + "/pipelines/" + str(row["id"]), headers=headers, params={"with_stats": "true"}
                    )
                    if (
                        not isinstance(detail, dict)
                        or detail.get("id") != row["id"]
                        or detail.get("project_id") != int(binding.native_id)
                        or detail.get("sha") != row["sha"]
                        or detail.get("status") != row["status"]
                    ):
                        raise HTTPException(409, detail={"code": "source_read_unavailable"})
                    data.append(detail)
        current = await repository(client, headers)
        if current != selected:
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
    payload = linked_payload if linked_payload is not None else json.dumps(data, separators=(",", ":")).encode()
    if len(payload) > MAX_RESPONSE:
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    result = {
        "payload": base64.b64encode(payload).decode(),
        "complete": complete,
        "private": selected["visibility"] != "public" and not kind.startswith("story_"),
    }
    if kind in ("deployment", "deployment_detail"):
        result["source_native_id"] = binding.native_id
    return result


async def linear_collection_page(binding, credential, secrets, kind, page, limit, *, client=None):
    from src.product_onboarding.expanded_provider import material

    if (
        kind not in ("team", "issue")
        or kind == "team"
        and page != 1
        or binding.namespace != "/"
        or not isinstance(binding.native_id, str)
        or not re.fullmatch(r"[0-9a-fA-F-]{36}", binding.native_id)
        or not isinstance((binding.observed or {}).get("credential_version"), str)
        or credential is None
        or credential.id != binding.credential_id
        or credential.org_id != binding.tenant_id
    ):
        raise HTTPException(409, detail={"code": "source_read_unavailable"})
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    try:
        base, token, version = await material(credential, secrets, expected_version=binding.observed["credential_version"])
        headers = {"Authorization": token if credential.credential_type == "api_key" else "Bearer " + token}

        async def query(document):
            async with client.stream("POST", base, json={"query": document}, headers=headers) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > MAX_RESPONSE:
                        raise ValueError()
                    data.extend(chunk)
                return bytes(data), json.loads(data)

        selected_query = "query { team(id: " + json.dumps(binding.native_id) + ") { id name } }"
        _, selected = await query(selected_query)
        if selected.get("errors") or selected["data"]["team"]["id"] != binding.native_id:
            raise ValueError()
        payload, complete = json.dumps(selected, separators=(",", ":")).encode(), True
        if kind == "issue":
            cursor = None
            seen_cursors = set()
            for index in range(1, page + 1):
                after = ", after: " + json.dumps(cursor) if cursor is not None else ""
                document = (
                    "query { team(id: "
                    + json.dumps(binding.native_id)
                    + ") { id issues(first: "
                    + str(limit)
                    + after
                    + ") { nodes { id identifier number title description url priority estimate createdAt updatedAt "
                    "startedAt completedAt canceledAt state { id name type } assignee { id } creator { id } cycle { id } "
                    "parent { id } labels(first: 50) { nodes { id name } } } pageInfo { hasNextPage endCursor } } } }"
                )
                payload, data = await query(document)
                team = data["data"]["team"]
                issues = team["issues"]
                nodes, paging = issues["nodes"], issues["pageInfo"]
                if (
                    data.get("errors")
                    or team["id"] != binding.native_id
                    or not isinstance(nodes, list)
                    or len(nodes) > limit
                    or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] for item in nodes)
                    or len({item["id"] for item in nodes}) != len(nodes)
                    or type(paging["hasNextPage"]) is not bool
                    or paging["hasNextPage"]
                    and (
                        len(nodes) != limit
                        or not isinstance(paging["endCursor"], str)
                        or not 1 <= len(paging["endCursor"]) <= 448
                        or paging["endCursor"] in seen_cursors
                    )
                    or not paging["hasNextPage"]
                    and index != page
                    or paging["hasNextPage"]
                    and index == 5
                ):
                    raise ValueError()
                cursor, complete = paging["endCursor"], not paging["hasNextPage"]
                if not complete:
                    seen_cursors.add(cursor)
        if await asyncio.to_thread(secrets.current_version_id, credential.secret_arn) != version:
            raise ValueError()
        return {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": False}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    finally:
        if own_client:
            await client.aclose()


async def provider_page(
    binding,
    connection,
    secrets,
    kind,
    page,
    limit,
    *,
    client=None,
    github_client=None,
    db=None,
    product_id=None,
    page_token=None,
    window=None,
    parent=None,
    deployment_id=None,
):
    if binding.provider == "atlassian-mcp":
        if not 1 <= limit <= 100:
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        return await shared_jira_page(db, binding, connection, product_id, page, kind, limit, page_token)
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    close_github = False
    source_repository_url = None
    deployment_commit = None
    deployment_detail = None
    try:
        if not 1 <= page <= 10000 or not 1 <= limit <= 100 or binding.provider == "linear" and page > 5:
            raise ValueError()
        if binding.provider == "sonarqube" and isinstance(connection, UserCredential):
            return await sonar_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if binding.provider == "argocd" and isinstance(connection, UserCredential):
            return await argo_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if binding.provider == "slack" and isinstance(connection, UserCredential):
            return await slack_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if binding.provider == "pagerduty" and isinstance(connection, UserCredential):
            return await pagerduty_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if binding.provider == "jenkins" and isinstance(connection, UserCredential):
            return await jenkins_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if binding.provider == "gitlab" and isinstance(connection, UserCredential):
            return await gitlab_collection_page(
                binding, connection, secrets, kind, page, limit, client=client, parent=parent, window=window, deployment_id=deployment_id
            )
        if binding.provider == "gitlab" and binding.managed_gitlab_product_id:
            return await native_gitlab_collection_page(
                binding, connection, kind, page, limit, parent=parent, window=window, deployment_id=deployment_id
            )
        if binding.provider == "linear" and isinstance(connection, UserCredential):
            return await linear_collection_page(binding, connection, secrets, kind, page, limit, client=client)
        if not NATIVE_ID.fullmatch(binding.native_id):
            raise ValueError()
        if binding.provider == "github" and isinstance(connection, ChannelTenantMap):
            if binding.tenant_id != connection.org_id or connection.provider != "github" or binding.namespace != str(connection.provider_scope_id):
                raise ValueError()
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
            suffix = {
                "repository": "",
                "issue": "/issues",
                "story_issue": "/issues",
                "pull_request": "/pulls",
                "workflow_run": "/actions/runs",
                "deployment": "/deployments",
                "story_event": "/issues",
                "story_merge": "/issues",
                "story_review": "/pulls",
            }.get(kind)
            if (
                suffix is None
                and kind != "deployment_status"
                or kind == "repository"
                and page != 1
                or kind in ("workflow_run", "deployment_status")
                and limit > 10
                or kind == "deployment_status"
                and not NATIVE_ID.fullmatch(deployment_id or "")
                or kind != "deployment_status"
                and deployment_id is not None
            ):
                raise ValueError()
            headers_auth = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            if kind in ("deployment", "deployment_status"):
                owner = (repository.get("owner") or {}).get("login")
                name = repository.get("name")
                if (
                    not isinstance(owner, str)
                    or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", owner)
                    or not isinstance(name, str)
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name)
                    or name in (".", "..")
                    or repository.get("full_name") != owner + "/" + name
                ):
                    raise ValueError()
                source_repository_url = "https://api.github.com/repos/" + owner + "/" + name
            if kind == "deployment_status":
                base = source_repository_url + "/deployments/" + deployment_id
                deadline = time.monotonic() + 30
                detail, _ = await bounded_read(client, base, headers=headers_auth)
                selected = json.loads(detail)
                deployment_detail = detail
                if selected.get("id") != int(deployment_id) or selected.get("repository_url") != source_repository_url:
                    raise ValueError()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HTTPException(409, detail={"code": "collection_incomplete"})
                try:
                    payload, headers = await asyncio.wait_for(
                        bounded_read(
                            client,
                            base + "/statuses",
                            headers=headers_auth,
                            params={"per_page": limit, "page": page},
                            timeout=remaining,
                        ),
                        timeout=remaining,
                    )
                except TimeoutError:
                    raise HTTPException(409, detail={"code": "collection_incomplete"}) from None
                statuses = json.loads(payload)
                if (
                    len(detail) + len(payload) > MAX_RESPONSE
                    or not isinstance(statuses, list)
                    or len(statuses) > limit
                    or any(
                        not isinstance(item, dict)
                        or type(item.get("id")) is not int
                        or item["id"] < 1
                        or item.get("deployment_url") != base
                        or not isinstance(item.get("state"), str)
                        or not isinstance(item.get("created_at"), str)
                        for item in statuses
                    )
                    or len({item["id"] for item in statuses}) != len(statuses)
                ):
                    raise ValueError()
                # Retain the provider commit bytes separately from statuses.
                # The selected installation/repository and existing deadline
                # fence this read; caller-supplied URLs are never followed.
                sha = selected.get("sha")
                if sha is not None:
                    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
                        raise ValueError()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise HTTPException(409, detail={"code": "collection_incomplete"})
                    try:
                        deployment_commit, _ = await asyncio.wait_for(
                            bounded_read(client, source_repository_url + "/commits/" + sha, headers=headers_auth, timeout=remaining),
                            timeout=remaining,
                        )
                    except TimeoutError:
                        raise HTTPException(409, detail={"code": "collection_incomplete"}) from None
                    commit = json.loads(deployment_commit)
                    if (
                        len(detail) + len(payload) + len(deployment_commit) > MAX_RESPONSE
                        or commit.get("sha") != sha
                        or commit.get("url") != source_repository_url + "/commits/" + sha
                        or not isinstance((commit.get("commit") or {}).get("committer", {}).get("date"), str)
                    ):
                        raise ValueError()
            elif kind in ("story_event", "story_merge", "story_review"):
                payload, complete = await story_linked_page(
                    client,
                    "https://api.github.com/repositories/" + binding.native_id,
                    headers_auth,
                    "github",
                    binding.native_id,
                    kind,
                    page,
                    limit,
                    *parent,
                )
                headers = {}
            elif kind == "workflow_run":
                owner = (repository.get("owner") or {}).get("login")
                name = repository.get("name")
                if (
                    not isinstance(owner, str)
                    or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", owner)
                    or not isinstance(name, str)
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name)
                    or name in (".", "..")
                    or repository.get("full_name") != owner + "/" + name
                ):
                    raise ValueError()
                base = "https://api.github.com/repos/" + owner + "/" + name + "/actions/runs"
                # One run per page allows all five supported attempts to fit.
                call_limit = 11 if limit == 1 else 5
                calls, total_bytes = 0, 0
                deadline = time.monotonic() + 30

                async def actions_read(url, *, params=None):
                    nonlocal calls, total_bytes
                    remaining = deadline - time.monotonic()
                    if calls >= call_limit or remaining <= 0:
                        raise HTTPException(409, detail={"code": "collection_incomplete"})
                    calls += 1
                    try:
                        body, response_headers = await asyncio.wait_for(
                            bounded_read(client, url, headers=headers_auth, params=params, timeout=remaining, actions=True),
                            timeout=remaining,
                        )
                    except TimeoutError:
                        raise HTTPException(409, detail={"code": "collection_incomplete"}) from None
                    total_bytes += len(body)
                    if total_bytes > MAX_RESPONSE or time.monotonic() > deadline:
                        raise HTTPException(409, detail={"code": "collection_incomplete"})
                    return body, response_headers

                payload, headers = await actions_read(base, params={"per_page": limit, "page": page})
                listed = json.loads(payload)
                runs = listed["workflow_runs"]
                if not isinstance(runs, list) or len(runs) > limit or type(listed["total_count"]) is not int:
                    raise ValueError()
                observed = set()
                for run in runs:
                    run_id, attempts = run.get("id"), run.get("run_attempt")
                    if (
                        type(run_id) is not int
                        or run_id < 1
                        or run_id in observed
                        or type(attempts) is not int
                        or not 1 <= attempts <= 5
                        or (run.get("repository") or {}).get("id") != int(binding.native_id)
                    ):
                        raise ValueError()
                    observed.add(run_id)
                    run["attempts"] = []
                    for attempt in range(1, attempts + 1):
                        detail, _ = await actions_read(base + "/" + str(run_id) + "/attempts/" + str(attempt))
                        detail = json.loads(detail)
                        if (
                            detail.get("id") != run_id
                            or detail.get("run_attempt") != attempt
                            or (detail.get("repository") or {}).get("id") != int(binding.native_id)
                        ):
                            raise ValueError()
                        jobs, _ = await actions_read(
                            base + "/" + str(run_id) + "/attempts/" + str(attempt) + "/jobs",
                            params={"per_page": 100, "page": 1},
                        )
                        jobs = json.loads(jobs)
                        entries = jobs["jobs"]
                        if (
                            type(jobs.get("total_count")) is not int
                            or jobs["total_count"] != len(entries)
                            or not isinstance(entries, list)
                            or len(entries) > 100
                            or any(job.get("run_id") != run_id or job.get("run_attempt") != attempt for job in entries)
                            or len({job.get("id") for job in entries}) != len(entries)
                        ):
                            raise ValueError()
                        run["attempts"].append({"run": detail, "jobs": entries})
                payload = json.dumps(listed, separators=(",", ":")).encode()
                if len(payload) > MAX_RESPONSE or listed["total_count"] < (page - 1) * limit + len(runs):
                    raise ValueError()
            elif kind not in ("story_event", "story_merge", "story_review"):
                params = {} if kind == "repository" else {"per_page": limit, "page": page}
                if kind != "deployment":
                    params["state"] = "all"
                if kind == "story_issue":
                    params.update(sort="updated", direction="asc")
                    if window:
                        params["since"] = window["cutoff"]
                if window and kind in ("issue", "pull_request"):
                    params.update(sort="created", direction="asc")
                    if kind == "issue":
                        params["since"] = window["cutoff"]
                payload, headers = await bounded_read(
                    client,
                    "https://api.github.com/repositories/" + binding.native_id + suffix,
                    headers=headers_auth,
                    params=params,
                )
                if kind == "story_issue":
                    payload = validate_story_issues(payload, "github", binding.native_id, limit)
                if kind == "deployment":
                    deployments = json.loads(payload)
                    if (
                        not isinstance(deployments, list)
                        or len(deployments) > limit
                        or any(
                            not isinstance(item, dict)
                            or type(item.get("id")) is not int
                            or item["id"] < 1
                            or item.get("repository_url") != source_repository_url
                            or not isinstance(item.get("created_at"), str)
                            for item in deployments
                        )
                        or len({item["id"] for item in deployments}) != len(deployments)
                    ):
                        raise ValueError()
            if kind not in ("story_event", "story_merge", "story_review"):
                complete = kind == "repository" or 'rel="next"' not in headers.get("link", "")
            if kind == "workflow_run" and (complete != (listed["total_count"] <= page * limit) or not complete and len(runs) != limit):
                raise ValueError()
            if kind == "workflow_run" and time.monotonic() > deadline:
                raise HTTPException(409, detail={"code": "collection_incomplete"})
            private = repository.get("private")
            if type(private) is not bool:
                raise ValueError()
            current = await github_client.get_installation_repository(int(connection.installation_id), int(binding.native_id))
            if (
                str(current.get("id")) != binding.native_id
                or str((current.get("owner") or {}).get("id")) != binding.namespace
                or current.get("private") is not private
                or kind in ("workflow_run", "deployment", "deployment_status")
                and current.get("full_name") != repository["full_name"]
            ):
                raise ValueError()
            if kind.startswith("story_"):
                private = False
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
        result = {"payload": base64.b64encode(payload).decode(), "complete": complete, "private": private}
        if source_repository_url is not None:
            result.update(source_native_id=binding.native_id, source_repository_url=source_repository_url)
        if deployment_detail is not None:
            result["deployment"] = base64.b64encode(deployment_detail).decode()
        if deployment_commit is not None:
            result["commit"] = base64.b64encode(deployment_commit).decode()
        return result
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
    kind: str = Query(
        pattern=r"^(repository|board|project|issue|story_issue|story_event|story_merge|story_review|story_note|pull_request|workflow_run|deployment|deployment_status|deployment_detail|application|sync_operation|channel|channel_message|service|incident|job|build|pipeline|pipeline_detail|team)$"
    ),
    page: int = Query(ge=1, le=10000),
    limit: int = Query(ge=1, le=100),
    parent_id: str | None = None,
    parent_number: str | None = None,
    story_id: str | None = None,
    story_number: str | None = None,
    deployment_id: str | None = None,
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
    binding = await db.get(ProductSourceBinding, (before["tenant_id"], before["binding_id"]), populate_existing=True)
    if (
        before["purpose"] != "collection"
        or job is None
        or binding is None
        or job.state != "running"
        or job.request.get("story_history", False) != kind.startswith("story_")
        or (kind in ("story_event", "story_merge", "story_review", "story_note")) != (parent_id is not None)
        or any(value is not None for value in (parent_number, story_id, story_number)) != (parent_id is not None)
        or parent_id is not None
        and not all(NATIVE_ID.fullmatch(value or "") for value in (parent_id, parent_number, story_id, story_number))
        or (kind in ("deployment_status", "deployment_detail")) != (deployment_id is not None)
        or deployment_id is not None
        and not NATIVE_ID.fullmatch(deployment_id)
        or kind == "deployment_detail"
        and page != 1
        or limit
        not in (
            (1, min(job.request["page_size"], 10))
            if (binding.provider, kind) == ("github", "workflow_run")
            else (
                min(job.request["page_size"], 10)
                if (binding.provider, kind) in (("gitlab", "pipeline_detail"), ("github", "workflow_run"), ("github", "deployment_status"))
                else job.request["page_size"],
            )
        )
        or operation.request.get("read_count", 0) >= job.request["page_limit"]
    ):
        raise HTTPException(409, detail={"code": "collection_page_bound"})
    # Story jobs must query their admitted window at the provider. Otherwise a
    # small recent-history request walks the oldest repository pages and can
    # exhaust its budget before reaching any selected story.
    window = {"cutoff": job.request["cutoff"], "until": job.created_at.isoformat()} if job.request.get("story_history") else None
    first_page = 1
    if job.request.get("source_refresh"):
        try:
            cursor = json.loads(job.request["continuation_cursor"]) if job.request.get("continuation_cursor") else {}
            if cursor.get("kind") == kind:
                first_page = cursor["page"]
            elif (
                job.request.get("insights_admission", {}).get("mode") == "repository.deployments.v1"
                and kind == "deployment"
                and cursor.get("kind") == "deployment_status"
            ):
                first_page = cursor["listing_page"]
            if type(first_page) is not int or not 1 <= first_page <= 10000:
                raise ValueError()
            window = {"cutoff": job.request["cutoff"], "until": cursor.get("until", job.created_at.isoformat())}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(409, detail={"code": "collection_page_bound"}) from None
    if not (1 <= page <= job.request["page_limit"] or first_page <= page < first_page + job.request["page_limit"]):
        raise HTTPException(409, detail={"code": "collection_page_bound"})
    if kind.startswith("story_"):
        job = await db.scalar(
            select(ProductOperation)
            .where(ProductOperation.tenant_id == before["tenant_id"], ProductOperation.id == job.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        reserved = job.request.get("story_nested_reserved", 0) if job is not None else 100
        if job is None or job.state != "running" or type(reserved) is not int or reserved > 80:
            raise HTTPException(409, detail={"code": "collection_page_bound"})
        job.request = {**job.request, "story_nested_reserved": reserved + 20}
        await db.commit()
    shared_issues = binding.provider == "atlassian-mcp" and kind == "issue"
    native_collection = binding.managed_gitlab_product_id is not None
    stored_request = dict(operation.request)
    product_id = operation.product_id
    page_token = None
    if shared_issues:
        if page != operation.request.get("jira_issue_page", 1) or page > 1 and not operation.request.get("jira_next_token"):
            raise HTTPException(409, detail={"code": "collection_page_bound"})
        page_token = operation.request.get("jira_next_token")
    elif not native_collection:
        operation.request = {**operation.request, "read_count": operation.request.get("read_count", 0) + 1}
        await db.commit()
    if native_collection:
        from src.products.source_routes import collection_native_connection
        from src.shared.models.vault import CredentialServiceDelegation

        delegation = await db.get(CredentialServiceDelegation, operation.request["delegation_id"], populate_existing=True)
        connection = await collection_native_connection(db, delegation, binding) if delegation is not None else None
        if connection is None:
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        await db.commit()
    else:
        connection = await db.get(
            ChannelTenantMap if binding.installation_id else UserCredential, binding.installation_id or binding.credential_id, populate_existing=True
        )
    personal_instance = None
    personal_scope = binding.namespace
    operation_id = operation.id
    if binding.provider == "gitlab" and binding.namespace.startswith("user:"):
        from src.internal.profile_discovery_authority import gitlab_personal_identity
        from src.product_onboarding.expanded_provider import material

        if connection is None or connection.user_id != operation.actor_id:
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        base, _, _ = await material(connection, secrets, expected_version=(binding.observed or {}).get("credential_version"))
        personal_instance = base.removesuffix("/api/v4")
        if not await gitlab_personal_identity(db, before["tenant_id"], operation_id, personal_scope, personal_instance):
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
    result = await provider_page(
        binding,
        connection,
        secrets,
        kind,
        page,
        limit,
        db=db,
        product_id=product_id,
        page_token=page_token,
        window=window,
        parent=(parent_id, parent_number, story_id, story_number) if parent_id else None,
        deployment_id=deployment_id,
    )
    db.expire_all()
    after = await read_context(handle, request, response, db, authorizer)
    if (
        before != after
        or personal_instance is not None
        and not await gitlab_personal_identity(db, before["tenant_id"], operation_id, personal_scope, personal_instance)
    ):
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    if native_collection:
        operation = await db.scalar(
            select(ProductOperation)
            .where(ProductOperation.tenant_id == before["tenant_id"], ProductOperation.id == operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        job = await db.get(ProductOperation, (before["tenant_id"], stored_request["job_id"]), populate_existing=True)
        current_binding = await db.get(ProductSourceBinding, (before["tenant_id"], before["binding_id"]), populate_existing=True)
        delegation = await db.get(CredentialServiceDelegation, stored_request["delegation_id"], populate_existing=True)
        current_connection = await collection_native_connection(db, delegation, current_binding) if delegation and current_binding else None
        if operation is None or operation.request != stored_request or job is None or job.state != "running" or current_connection != connection:
            raise HTTPException(409, detail={"code": "stale_connector_context"})
        operation.request = {**stored_request, "read_count": stored_request.get("read_count", 0) + 1}
        await db.commit()
    response.headers["Cache-Control"] = "no-store"
    if shared_issues:
        if page > 1 and (
            result["connection_revision"] != stored_request.get("jira_connection_revision")
            or result["next_token"] is not None
            and result["next_token"] in stored_request.get("jira_seen_tokens", [])
        ):
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        next_token = result.pop("next_token")
        operation.request = {
            **stored_request,
            "read_count": stored_request.get("read_count", 0) + 1,
            "jira_issue_page": page + 1,
            "jira_next_token": next_token,
            "jira_connection_revision": result.pop("connection_revision"),
            "jira_seen_tokens": stored_request.get("jira_seen_tokens", []) + ([next_token] if next_token else []),
        }
        await db.commit()
    if (after["provider"], kind) in (("gitlab", "deployment_detail"), ("github", "deployment_status")):
        from src.internal.connector_deployment_policy import register_deployment_page

        current = await read_context(handle, request, response, db, authorizer)
        if current != after:
            raise HTTPException(409, detail={"code": "stale_connector_context"})
        await register_deployment_page(db, current, operation_id, kind, result, limit)
    elif kind.startswith("story_"):
        from src.internal.connector_story_policy import register_story_page

        current = await read_context(handle, request, response, db, authorizer)
        if current != after:
            raise HTTPException(409, detail={"code": "stale_connector_context"})
        await register_story_page(db, current, operation_id, kind, result, limit, story_native_rows, parent_id)
    elif (after["provider"], kind) in (("gitlab", "pipeline_detail"), ("github", "workflow_run"), ("github", "repository")):
        from src.internal.connector_pipeline_policy import register_pipeline_page

        current = await read_context(handle, request, response, db, authorizer)
        if current != after:
            raise HTTPException(409, detail={"code": "stale_connector_context"})
        await register_pipeline_page(db, current, operation_id, kind, result, limit, story_native_rows)
    return result
