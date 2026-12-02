"""Bounded execution evidence retained with its existing Product operation."""

import hashlib
import json
import re

from src.products.models import ProductOperation
from src.shared.models.base import utcnow

MAX_PAGES = 5
MAX_BYTES = 128 * 1024
RECEIPT_BYTES = 1024 * 1024
FUNCTIONS = {
    "jenkins": "github.com/apache/devlake/plugins/jenkins/api.ADPListRemoteScopes",
    "argocd": "github.com/apache/devlake/plugins/argocd/api.ADPListRemoteScopes",
    "sonarqube": "github.com/apache/devlake/plugins/sonarqube/api.ADPListRemoteScopes",
    "github": "profileBroker.read/native-projection",
    "jira": "profileBroker.read/native-projection",
}
ACTIONS = {
    "jenkins": "jenkins.job.read",
    "argocd": "argocd.application.read",
    "sonarqube": "sonarqube.project.read",
    "github": "github.installation.repositories",
    "jira": "jira.project.boards",
}


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


async def record_broker(db, work, response):
    """Called only after the broker's real read and its current-authority recheck.

    Retain the last pending callback, never provider bodies/URLs/auth headers.
    Operation expiry and deletion also govern these observations.
    """
    operation = await db.get(ProductOperation, (work["tenant_id"], work["operation_id"]), populate_existing=True)
    pending = {
        "work": work,
        "action": ACTIONS[work["provider"]],
        "response_sha256": digest(response),
        "observed_at": utcnow().isoformat(),
    }
    receipt = {**(operation.receipt or {}), "broker_observation": pending}
    if len(encoded(receipt)) > RECEIPT_BYTES:
        receipt.pop("broker_observation")
    operation.receipt = receipt
    await db.commit()


def capture_page(request, result):
    """Keep the actual Go response only when every retained field is safe.

    Older Go releases still serve discovery; absent attribution cannot produce
    qualification evidence. It never becomes a fabricated default provenance.
    """
    from src.product_onboarding.discovery import root_scope, safe_candidate

    runtime = result.get("execution")
    fields = {"request", "customization_commit", "source_manifest_sha256", "executable_sha256", "provider_function"}
    if (
        not isinstance(runtime, dict)
        or set(runtime) != fields
        or runtime["request"] != request
        or runtime["provider_function"] != FUNCTIONS.get(request["provider"])
        or not isinstance(runtime["customization_commit"], str)
        or not re.fullmatch(r"[a-f0-9]{40}", runtime["customization_commit"])
        or any(
            not isinstance(runtime[field], str) or not re.fullmatch(r"[a-f0-9]{64}", runtime[field])
            for field in ("source_manifest_sha256", "executable_sha256")
        )
        or set(result) != {"contract_version", "items", "coverage", "next_cursor", "execution"}
    ):
        return None
    for item in result["items"]:
        # Validate the digest when translating SonarQube's empty root namespace;
        # retain the original Go page below as execution evidence.
        candidate = root_scope(item) if request["provider"] == "sonarqube" and item.get("namespace") == "" else item
        safe = safe_candidate(candidate)
        if (
            safe is None
            or set(item) - (set(safe) | {"provenance", "upstream_revision"})
            or any(safe.get(field) != candidate.get(field) for field in safe if field != "observed_at")
            or item.get("provenance") != "observation_only"
            or "upstream_revision" in item
            and not re.fullmatch(r"observation-sha256:[a-f0-9]{64}", item["upstream_revision"])
        ):
            return None
    return {"runtime": runtime, "page": {key: value for key, value in result.items() if key != "execution"}}


async def admit_page(db, operation, receipt):
    """Join separately recorded broker evidence only after page admission checks.

    Five pages / 128 KiB per operation; excess invalidates evidence, not discovery.
    Do not silently drop pages and present the remainder as a complete trace.
    """
    captured = getattr(operation, "_devlake_page_evidence", None)
    await db.refresh(operation, attribute_names=["receipt"])
    persisted = operation.receipt or {}
    pending = persisted.get("broker_observation")
    if not isinstance(captured, dict) or not isinstance(pending, dict):
        return {**receipt, "execution_pages": [], "execution_status": "unavailable"}
    request = captured["runtime"]["request"]
    work = pending.get("work")
    if (
        not isinstance(work, dict)
        or any(work.get(key) != value for key, value in request.items())
        or pending.get("action") != ACTIONS[request["provider"]]
    ):
        return {**receipt, "execution_pages": [], "execution_status": "unavailable"}
    if receipt.get("execution_status") == "unavailable":
        return receipt
    pages = [*(receipt.get("execution_pages") or []), {**captured, "broker": pending}]
    result = {**receipt, "execution_pages": pages, "execution_status": "recorded"}
    if (
        receipt.get("execution_status") == "limit_exceeded"
        or len(pages) > MAX_PAGES
        or len(encoded(pages)) > MAX_BYTES
        or len(encoded(result)) > RECEIPT_BYTES
    ):
        result.update(execution_pages=[], execution_status="limit_exceeded")
    return result
