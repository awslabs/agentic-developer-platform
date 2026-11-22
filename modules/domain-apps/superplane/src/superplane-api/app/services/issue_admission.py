"""Admit only the live issue worker to existing registered-deployment routes."""

import hashlib
import re
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from superplane_auth.policy import TokenCandidate

from app.models.organization import Organization
from app.models.workspace import Workspace


async def candidate(request, db):
    matched = re.fullmatch(
        r"/workspaces/([0-9a-f-]{36})/(?:deployments|batch-jobs)(/preview)?",
        request.url.path,
    )
    if (
        matched is None
        or request.method not in {"POST", "GET"}
        or (request.method == "GET" and matched[2])
        or request.headers.get("authorization", "").lower().startswith("bearer ")
    ):
        raise HTTPException(
            403, "issue authority is limited to registered deployment admission"
        )
    workspace_id = matched[1]
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError:
        raise HTTPException(
            403, "registered issue workspace identity invalid"
        ) from None
    row = (
        await db.execute(
            select(Workspace.org_id, Organization.adp_org_id)
            .join(Organization, Organization.id == Workspace.org_id)
            .where(Workspace.id == workspace_uuid)
        )
    ).one_or_none()
    if row is None or not row[1]:
        raise HTTPException(403, "registered issue workspace unavailable")
    reader = getattr(request.app.state, "current_identity_reader", None)
    transport = getattr(reader, "transport", None)
    if transport is None:
        raise HTTPException(503, "protected issue admission unavailable")
    raw = await request.body()
    digest = hashlib.sha256(
        request.method.encode() + b"\n" + request.url.path.encode() + b"\n" + raw
    ).hexdigest()
    from app.adapters.operation_dispatch import ProducerRefusedError

    try:
        admitted = await transport.post(
            "/issue-admission",
            {
                "domain": "superplane",
                "org_id": str(row[0]),
                "workspace_id": workspace_id,
                "request_sha256": digest,
                "run_credential": request.headers.get("x-adp-run-credential", ""),
                "workload_token": request.headers.get("x-adp-workload-token", ""),
            },
            distinguish_denial=True,
        )
    except ProducerRefusedError:
        raise HTTPException(403, "original issue admission refused") from None
    except Exception:
        raise HTTPException(503, "protected issue admission unavailable") from None
    if (
        admitted.get("version") != 1
        or admitted.get("org_id") != str(row[0])
        or admitted.get("adp_org_id") != row[1]
        or admitted.get("workspace_id") != workspace_id
        or admitted.get("request_sha256") != digest
        or not admitted.get("subject")
        or not admitted.get("product_run_id")
    ):
        raise HTTPException(403, "protected issue admission identity differs")
    if request.method == "POST":
        body = await request.json()
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("planning"), dict)
            or body.get("product_run_id") != admitted["product_run_id"]
        ):
            raise HTTPException(
                403,
                "deployment must name its authenticated issue run and planning handoff",
            )
    request.state.issue_admission = admitted
    return TokenCandidate(
        admitted["subject"], row[1], "protected-issue-run", "human"
    ), {}
