"""Bind registered deployment actions to their original live issue worker."""

import hashlib
import re
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from superplane_auth.policy import TokenCandidate

from app.models.organization import Organization
from app.models.workspace import Workspace


async def candidate(request, db, *, compute_connection=None):
    execution = re.fullmatch(
        r"/workspaces/([0-9a-f-]{36})/deployments/([0-9a-f-]{36})/execution",
        request.url.path,
    )
    matched = re.fullmatch(
        r"/workspaces/([0-9a-f-]{36})/(?:deployments|batch-jobs)(/preview)?",
        request.url.path,
    )
    catalog = re.fullmatch(
        r"/workspaces/([0-9a-f-]{36})/(?:deployment-profiles|batch-profiles)",
        request.url.path,
    )
    if (
        (matched is None and execution is None and catalog is None)
        or (catalog is not None and request.method != "GET")
        or request.method not in {"POST", "GET"}
        or (request.method == "GET" and matched is not None and matched[2])
        or bool(request.url.query)
        or request.headers.get("authorization", "").lower().startswith("bearer ")
    ):
        raise HTTPException(
            403, "issue authority is limited to registered deployment admission"
        )
    workspace_id = (execution or matched or catalog)[1]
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
    from app.services.compute_connection import from_operation, validate_descriptor

    original = None
    if execution is not None:
        from harness_jobs.identity import decode_payload

        from app.models.deployment import Deployment

        try:
            deployment_id = uuid.UUID(execution[2])
        except ValueError:
            raise HTTPException(
                403, "registered issue deployment identity invalid"
            ) from None
        deployment = await db.scalar(
            select(Deployment)
            .where(
                Deployment.id == deployment_id,
                Deployment.org_id == row[0],
                Deployment.workspace_id == workspace_uuid,
            )
            .execution_options(populate_existing=True)
        )
        try:
            original = decode_payload(deployment.controller_request_payload)
        except (AttributeError, TypeError, ValueError):
            raise HTTPException(
                403, "deployment does not belong to this issue run"
            ) from None
        sealed = from_operation(original)
        if compute_connection is not None and compute_connection != sealed:
            raise HTTPException(403, "approved compute connection differs")
        compute_connection = sealed
    if compute_connection is not None:
        compute_connection = validate_descriptor(compute_connection)
    reader = getattr(request.app.state, "current_identity_reader", None)
    transport = getattr(reader, "transport", None)
    if transport is None:
        raise HTTPException(503, "protected issue admission unavailable")
    raw = await request.body()
    if catalog is not None and raw:
        raise HTTPException(403, "profile discovery does not accept a request body")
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
                **(
                    {"compute_connection": compute_connection}
                    if compute_connection is not None
                    else {}
                ),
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
    if compute_connection is not None:
        if not admitted.get("user_id") or admitted.get("compute_connection") != {
            **compute_connection,
            "owner_user_id": admitted["user_id"],
            "org_id": row[1],
        }:
            raise HTTPException(403, "current compute connection consent differs")
    elif "compute_connection" in admitted:
        raise HTTPException(403, "unexpected compute connection consent")
    if execution is not None:
        try:
            if original.parameters.get("product_run_id") != admitted["product_run_id"]:
                raise ValueError("different original issue")
        except (AttributeError, TypeError, ValueError):
            raise HTTPException(
                403, "deployment does not belong to this issue run"
            ) from None
        if request.method == "POST":
            body = await request.json()
            if (
                not isinstance(body, dict)
                or set(body) != {"action"}
                or not isinstance(body["action"], str)
                or not re.fullmatch(
                    r"(?:launch|down|(?:wireguard-node|wireguard-gateway|join-node|finalize-node|cleanup-node)-(?:0|[1-9][0-9]*))",
                    body["action"],
                )
            ):
                raise HTTPException(403, "unsupported original issue execution action")
    elif request.method == "POST":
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
