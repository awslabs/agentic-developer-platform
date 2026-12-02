"""Single-writer dynamic registrations, independent of deployment-owned SSM roots.

The table contains public binding metadata and webhook token hashes, never tokens.
The reconciler alone writes; gateway/engine scan and ingress can only GetItem.
"""

import hashlib
import os
import time

import boto3
from botocore.config import Config

from src.gitlab.config import region

_cache = None


def identity(instance, project_id):
    return f"{hashlib.sha256(instance.encode()).hexdigest()}:{project_id}"


def table():
    return boto3.resource("dynamodb", region_name=region(), config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1})).Table(
        os.environ["ADP_GITLAB_AUTOMATION_TABLE"]
    )


def read_rows(*, refresh=False):
    global _cache
    name = os.getenv("ADP_GITLAB_AUTOMATION_TABLE")
    if not name:
        return []
    if not refresh and _cache and _cache[0] == name and time.monotonic() < _cache[1]:
        return _cache[2]
    store, rows, cursor = table(), [], {}
    # No silently truncated registry. Exceeding the bound fails closed.
    for _ in range(100):
        page = store.scan(ConsistentRead=True, **cursor)
        rows.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            # A cached lease must not expire while a renewed live registration
            # remains hidden behind the cache. Re-read at the nearest future
            # lease boundary; expired/inactive rows still grant no authority.
            now = time.time()
            remaining = [int(row.get("lease_until", 0)) - now for row in rows if row.get("active") and int(row.get("lease_until", 0)) > now]
            _cache = name, time.monotonic() + min([15, *remaining]), rows
            return rows
        cursor = {"ExclusiveStartKey": page["LastEvaluatedKey"]}
    raise ValueError("GitLab registry pagination limit")


def bindings(*, include_pending=False, refresh=False):
    from src.agentauth.root_bindings import RootBinding

    result = []
    for row in read_rows(refresh=refresh):
        if not include_pending and (not row.get("active") or int(row.get("lease_until", 0)) <= time.time()):
            continue
        binding = RootBinding.model_validate_json(row["binding"])
        if not binding.managed or binding.source != "gitlab" or row["id"] != identity(binding.instance, binding.project_id):
            raise ValueError("GitLab registry identity mismatch")
        result.append(binding)
    return result


def publish(binding, webhook_token, *, active, lease_seconds=180):
    item = {
        "id": identity(binding.instance, binding.project_id),
        "binding": binding.model_dump_json(),
        "webhook_sha256": hashlib.sha256(webhook_token.encode()).hexdigest(),
        "active": active,
        "lease_until": int(time.time()) + lease_seconds if active else 0,
    }
    store = table()
    if not active:
        current = store.get_item(Key={"id": item["id"]}, ConsistentRead=True).get("Item")
        if current and current.get("binding") == item["binding"] and current.get("webhook_sha256") == item["webhook_sha256"]:
            # An ordinary health pass must not interrupt existing agent roots.
            return
    store.put_item(Item=item)


def deactivate(binding):
    table().update_item(
        Key={"id": identity(binding.instance, binding.project_id)},
        UpdateExpression="SET #active = :off, #lease = :zero",
        ExpressionAttributeNames={"#active": "active", "#lease": "lease_until"},
        ExpressionAttributeValues={":off": False, ":zero": 0},
    )


def merge(static, dynamic):
    """Adoption may move a credential, never its tenant/Product/Project/bot identity."""
    result = list(static)
    for binding in dynamic:
        matches = [row for row in result if row.source == "gitlab" and (row.instance, row.project_id) == (binding.instance, binding.project_id)]
        if len(matches) > 1:
            raise ValueError("Duplicate GitLab registration")
        if matches:
            old = matches[0]
            if any(
                getattr(old, key) != getattr(binding, key)
                for key in ("tenant_id", "product_id", "adp_project_id", "repo", "agent_user_id", "producer_role")
            ):
                raise ValueError("Conflicting GitLab registration")
            result.remove(old)
        result.append(binding)
    return result


def registered_roots(static):
    all_bindings = bindings(include_pending=True)
    # An adopted static entry must never reappear when automation is disabled,
    # its lease expires, or a replacement is being prepared.
    merged = merge(static, all_bindings)
    live = {row["id"] for row in read_rows() if row.get("active") and int(row.get("lease_until", 0)) > time.time()}
    return [binding for binding in merged if not binding.managed or identity(binding.instance, binding.project_id) in live]
