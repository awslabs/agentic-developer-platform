"""Authenticate an automatically enrolled repository without reading bot tokens."""

import hashlib
import hmac
import json
import os
import re
import time

import boto3


def project(project_id):
    name = os.getenv("ADP_GITLAB_AUTOMATION_TABLE")
    instance = os.getenv("ADP_GITLAB_AUTOMATION_INSTANCE")
    if not name or not instance or type(project_id) is not int or project_id < 1:
        return None
    key = f"{hashlib.sha256(instance.encode()).hexdigest()}:{project_id}"
    return (
        boto3.resource("dynamodb")
        .Table(name)
        .get_item(Key={"id": key}, ConsistentRead=True)
        .get("Item")
    )


def authenticate(headers):
    token = headers.get("x-gitlab-token", "")
    if not isinstance(token, str) or not token.startswith("adp1."):
        return None
    match = re.fullmatch(r"adp1\.([0-9a-f]{64})\.([1-9][0-9]{0,18})\.([A-Za-z0-9_-]{43})", token)
    if match is None:
        return None
    if (
        match[1]
        != hashlib.sha256(os.getenv("ADP_GITLAB_AUTOMATION_INSTANCE", "").encode()).hexdigest()
    ):
        return None
    row = project(int(match[2]))
    if (
        not row
        or row["id"] != f"{match[1]}:{match[2]}"
        or not row.get("active")
        or int(row.get("lease_until", 0)) <= time.time()
        or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), row.get("webhook_sha256", "")
        )
    ):
        return None
    binding = json.loads(row["binding"])
    if binding.get("instance") != os.getenv("ADP_GITLAB_AUTOMATION_INSTANCE") or binding.get(
        "project_id"
    ) != int(match[2]):
        return None
    return {"instance": binding["instance"], "project_id": binding["project_id"]}
