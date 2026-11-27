"""Bind deployment observations to the exact bytes returned by the source broker."""

import base64
import hashlib
import json
import re

from fastapi import HTTPException

from src.internal.connector_pipeline_policy import register_verified_identities
from src.products.models import ProductOperation


def encoded(value):
    # Match encoding/json for the collector's compact native observation.
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .encode()
    )


def compact(raw):
    # Preserve JSON string/number spelling; encoding/json compacts RawMessage this way.
    text = raw.decode("utf-8")
    json.loads(text)
    text = re.sub(r'("(?:\\.|[^"\\])*")|\s+', lambda match: match[1] or "", text)
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .encode()
    )


def deployment_identities(current, kind, result, limit):
    source = current["source_selections"][0]
    provider = current["provider"]
    payload_bytes = base64.b64decode(result["payload"], validate=True)
    payload = json.loads(payload_bytes)
    repository = result.get("source_repository_url") if provider == "github" else None
    if provider == "gitlab" and kind == "deployment_detail":
        deployment_bytes = payload_bytes
        deployment, statuses = payload, [(payload, payload_bytes)]
    elif provider == "github" and kind == "deployment_status":
        from src.internal.connector_source_broker import story_native_rows

        deployment_bytes = base64.b64decode(result["deployment"], validate=True)
        deployment = json.loads(deployment_bytes)
        if not isinstance(payload, list) or len(payload) > min(limit, 10):
            raise ValueError("invalid deployment statuses")
        statuses = story_native_rows(payload_bytes, min(limit, 10)) or ([(None, b"null")] if result["complete"] else [])
        if not repository or deployment.get("repository_url") != repository:
            raise ValueError("foreign deployment repository")
    else:
        raise ValueError("unsupported deployment page")
    identifier = deployment.get("id")
    if (
        type(identifier) is not int
        or not 0 < identifier < 2**63
        or result["source_native_id"] != source["record_id"]
        or provider == "gitlab"
        and str(deployment.get("project_id", source["record_id"])) != source["record_id"]
    ):
        raise ValueError("foreign deployment")
    commit = json.loads(base64.b64decode(result["commit"], validate=True)) if result.get("commit") else None
    if commit is not None and (
        provider != "github" or commit.get("sha") != deployment.get("sha") or commit.get("url") != repository + "/commits/" + deployment["sha"]
    ):
        raise ValueError("foreign deployment commit")
    candidates = [(source, [])]
    for status, status_bytes in statuses:
        status_id = identifier if status is None else status.get("id")
        if (
            type(status_id) is not int
            or not 0 < status_id < 2**63
            or provider == "gitlab"
            and (status_id != identifier or not status.get("status"))
            or provider == "github"
            and status is not None
            and (status.get("deployment_url") != repository + "/deployments/" + str(identifier) or not status.get("state"))
        ):
            raise ValueError("foreign deployment status")
        observation = (
            b'{"provider":'
            + encoded(provider)
            + b',"source_native_id":'
            + encoded(source["record_id"])
            + b',"source_repository_url":'
            + encoded(repository)
            + b',"deployment":'
            + compact(deployment_bytes)
            + b',"status":'
            + compact(status_bytes)
        )
        if commit is not None:
            observation += b',"commit":' + compact(base64.b64decode(result["commit"], validate=True))
        revision = hashlib.sha256(observation + b"}").hexdigest()
        identity = {
            **source,
            "record_type": "deployment_observation",
            "record_id": f"{identifier}:{status_id}:{revision[:16]}",
            "record_revision": revision,
        }
        candidates.append((identity, [source]))
    # The collector combines these same verified bytes, rather than the earlier list snapshot.
    result["deployment"] = base64.b64encode(deployment_bytes).decode()
    return candidates


async def register_deployment_page(db, current, operation_id, kind, result, limit):
    operation = await db.get(ProductOperation, (current["tenant_id"], operation_id), populate_existing=True)
    if (
        operation is None
        or operation.operation != "collectConnectorSource"
        or operation.state != "running"
        or operation.lease_owner != current["attempt_id"]
    ):
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    try:
        candidates = deployment_identities(current, kind, result, limit)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    await register_verified_identities(db, current, candidates)
