"""Public preview, adoption and durable operation recovery contracts."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.operation_authority_source import GrantBackedAuthority
from app.database import async_session_factory, get_session
from app.middleware.auth import get_current_org
from app.models.workspace import Workspace
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from app.schemas.workspace import CreateWorkspaceRequest, WorkspaceResponse
from app.services.onboarding import policy_for, preview
from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable

router = APIRouter(tags=["workspace-onboarding"])


class RegistrationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            from app.adapters.product_aws_session import refusal

            try:
                return await handler(request)
            except RequestValidationError:
                raise refusal(
                    422, "registration_input_invalid", "Registration inputs are invalid"
                ) from None
            except HTTPException as error:
                if isinstance(error.detail, dict) and all(
                    key in error.detail for key in ("code", "message", "checks")
                ):
                    raise
                codes = {
                    401: "authentication_required",
                    403: "registration_authority_denied",
                    404: "reference_not_found",
                    409: "registration_conflict",
                    422: "registration_input_invalid",
                    503: "registration_dependency_unavailable",
                }
                raise HTTPException(
                    error.status_code,
                    {
                        "code": codes.get(
                            error.status_code, "registration_unavailable"
                        ),
                        "message": "Registration request was refused",
                        "checks": [],
                    },
                    headers=error.headers,
                ) from None

        return handle


registration_router = APIRouter(route_class=RegistrationRoute)


@registration_router.post("/workspaces/register-existing-cluster", status_code=201)
async def register_existing_cluster(
    body: ExistingClusterRegistrationRequest,
    request: Request,
    response: Response,
    org_id: uuid.UUID = Depends(get_current_org),
):
    if body.placement == "management":
        from app.services.management_registration import register_management_workspace

        return await register_management_workspace(body, request, response, org_id)
    from app.adapters.product_aws_session import product_session, refusal
    from app.config import settings
    from app.services.existing_cluster_registration import (
        commit_existing_cluster,
        pinned_registration_request,
    )
    from app.services.existing_cluster_target import inspect_existing_target
    from app.services.registration_authority import require_registration_authority
    from app.services.registration_readiness import probe_registration_readiness

    caller = getattr(request.state, "caller", None)
    if caller is None:
        raise refusal(
            503,
            "registration_authority_unavailable",
            "Verified registration identity is unavailable",
        )
    if caller.principal.account_type != "human":
        raise refusal(
            403,
            "registration_authority_denied",
            "Human registration authority is required",
        )
    await require_registration_authority(request, org_id, caller)
    native_controller = settings.superplane_paid_worker_mode == "native-controller"
    if not native_controller:
        try:
            policy = policy_for(org_id)
        except ProvisioningRefused:
            raise refusal(
                403, "target_policy_denied", "The target is not authorized"
            ) from None
        except ProvisioningUnavailable:
            raise refusal(
                503, "target_policy_unavailable", "Target policy is unavailable"
            ) from None
        if (
            body.aws_account_id not in policy.permitted_target_accounts
            or body.region not in policy.permitted_regions
        ):
            raise refusal(
                403, "target_policy_denied", "The account or region is not authorized"
            )
    async with async_session_factory() as db:
        body = await pinned_registration_request(db, org_id, body)
    project_id, connection, session = await product_session(
        request.headers.get("authorization"), body
    )
    target = await inspect_existing_target(body, connection, session)
    body = body.model_copy(update={"project_id": project_id})

    def binding_for(actual_connection, actual_target):
        binding = {
            **body.model_dump(mode="json", exclude={"operation_id"}),
            **actual_target,
            "role_arn": actual_connection["scopes"]["role_arn"],
            "schema_version": 1,
        }
        if native_controller:
            from app.services.registration_target_policy import (
                require_registered_target_policy,
            )

            require_registered_target_policy(
                str(org_id), caller.source_org_id, str(body.operation_id), binding
            )
        return binding

    binding = binding_for(connection, target)

    async def revalidate():
        await require_registration_authority(request, org_id, caller)
        selected_project, current_connection, current_session = await product_session(
            request.headers.get("authorization"), body
        )
        if selected_project != project_id:
            raise refusal(
                409, "registration_conflict", "Product project binding changed"
            )
        current_target = await inspect_existing_target(
            body, current_connection, current_session
        )
        return (
            caller,
            binding_for(current_connection, current_target),
            current_connection,
        )

    timeout = min(settings.superplane_registration_timeout_seconds, 120)
    deadline = datetime.now(UTC) + timedelta(seconds=timeout)
    try:
        async with asyncio.timeout(timeout):
            readiness = await probe_registration_readiness(
                str(org_id),
                caller,
                str(body.operation_id),
                binding,
                deadline,
                connection=connection,
                session=session,
                revalidate=revalidate,
                composition=getattr(request.app.state, "trust_composition", None),
            )
    except TimeoutError:
        raise refusal(
            503, "registration_timeout", "Registration readiness timed out"
        ) from None
    if readiness.get("available") is not True:
        raise HTTPException(
            503,
            {
                "code": "execution_profile_unavailable",
                "message": "External target execution binding is not installed",
                "checks": [
                    {
                        "name": name,
                        "passed": False,
                        "checked_at": datetime.now(UTC).isoformat(),
                    }
                    for name in readiness.get("missing", [])
                ],
            },
        )
    async with async_session_factory() as db:
        registered = await commit_existing_cluster(
            db, org_id, caller, body, project_id, connection, target
        )
    response.status_code = 201 if registered["created"] else 200
    response.headers["Cache-Control"] = "no-store"
    return {
        "operation_id": str(body.operation_id),
        "workspace_id": str(registered["workspace_id"]),
        "cluster_id": str(registered["cluster_id"]),
        "cloud_account_id": str(registered["aws_account_id"]),
        "name": body.name,
        "namespace": body.namespace,
        "product_id": body.product_id,
        "project_id": project_id,
        "credential_reference_id": str(body.credential_reference_id),
        "cluster_arn": target["cluster_arn"],
        "binding": binding,
        "execution_profile_id": readiness["profiles"][0],
        "execution_profile_ids": readiness["profiles"],
        "registration_status": "registered",
        "ready_for_execution": True,
        "checks": [
            {"name": name, "passed": passed, "checked_at": readiness["checked_at"]}
            for name, passed in readiness["checks"].items()
        ],
    }


router.include_router(registration_router)


class PreviewWorkspaceRequest(CreateWorkspaceRequest):
    operation_id: uuid.UUID


class ContinuationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: uuid.UUID


class ContinuationRequest(ContinuationPreviewRequest):
    approval_id: uuid.UUID


def _composition(request):
    composition = getattr(request.app.state, "trust_composition", None)
    if composition is None:
        raise HTTPException(503, "operation authority is unavailable")
    return composition


@router.get("/workspaces/{workspace_id}/lifecycle-proposals")
async def lifecycle_proposals(
    workspace_id: uuid.UUID,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    from app.services.lifecycle_proposals import verified_proposal, workspace_scope
    from workspace_provisioning.artifacts import proposal
    from workspace_provisioning.runtime_config import LifecycleRefused

    composition = _composition(request)
    try:
        workspace, _ = await workspace_scope(db, org_id, workspace_id)
        async with composition.domain_connect() as connection:
            rows = await connection.fetch(
                "SELECT artifact_id FROM workspace_lifecycle_artifacts WHERE org_id=$1 AND workspace_id=$2 "
                "AND source_operation_id=$3 ORDER BY created_at DESC LIMIT 20",
                str(org_id),
                str(workspace_id),
                workspace.provisioning_operation_id,
            )
        proposals = []
        for row in rows:
            try:
                result = proposal(
                    await verified_proposal(
                        composition, org_id, workspace_id, row["artifact_id"]
                    )
                )
                # Completed bootstrap artifacts remain durable recovery evidence,
                # but are not plans a caller can approve or continue.
                if result["status"] == "awaiting_plan_approval":
                    proposals.append(result)
            except LifecycleRefused:
                continue
        return {"workspace_id": str(workspace_id), "proposals": proposals}
    except ProvisioningRefused:
        raise HTTPException(403, "workspace lifecycle access refused") from None
    except Exception:
        raise HTTPException(503, "workspace lifecycle proposals unavailable") from None


@router.post("/workspaces/{workspace_id}/lifecycle-proposals/{artifact_id}/preview")
async def preview_lifecycle_continuation(
    workspace_id: uuid.UUID,
    artifact_id: str,
    body: ContinuationPreviewRequest,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    from app.services.lifecycle_proposals import preview_continuation
    from workspace_provisioning.runtime_config import LifecycleRefused

    try:
        *_, result = await preview_continuation(
            _composition(request),
            db,
            org_id,
            workspace_id,
            artifact_id,
            body.operation_id,
        )
        return result
    except (ProvisioningRefused, LifecycleRefused) as error:
        raise HTTPException(409, str(error)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "workspace lifecycle preview unavailable") from None


@router.post("/workspaces/{workspace_id}/lifecycle-proposals/{artifact_id}/continue")
async def continue_workspace_lifecycle(
    workspace_id: uuid.UUID,
    artifact_id: str,
    body: ContinuationRequest,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    from app.services.lifecycle_proposals import continue_lifecycle
    from workspace_provisioning.runtime_config import LifecycleRefused

    try:
        return await continue_lifecycle(
            _composition(request),
            db,
            org_id,
            workspace_id,
            artifact_id,
            body.operation_id,
            body.approval_id,
        )
    except (ProvisioningRefused, LifecycleRefused) as error:
        raise HTTPException(409, str(error)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503, "workspace lifecycle admission unavailable; retain request identity"
        ) from None


@router.get("/capabilities")
async def onboarding_capabilities(
    request: Request, org_id: uuid.UUID = Depends(get_current_org)
):
    from workspace_provisioning.runtime_config import (
        LifecycleRefused,
        supported_runtime_modes,
        validate_runtime_config,
    )

    composition = getattr(request.app.state, "trust_composition", None)
    dispatcher = getattr(composition, "dispatcher", None)
    try:
        policy = policy_for(org_id)
        modes = set(policy.permitted_modes) & supported_runtime_modes(
            validate_runtime_config(policy.runtime)
        )
        ready = dispatcher is not None and await dispatcher.ready(str(org_id))
        ready = ready and bool(modes)
    except (ProvisioningRefused, ProvisioningUnavailable, LifecycleRefused):
        policy, modes, ready = None, set(), False
    return {
        "version": 1,
        "features": ["provider-connection-operation-id-v1"]
        + (["create-operation-id-v1", "adopt-operation-id-v1"] if ready else []),
        "modes": sorted(modes) if ready else [],
        "providers": ["aws"] if ready else [],
        "isolation_modes": sorted(policy.isolation_modes) if ready else [],
        "ready": bool(ready),
    }


@router.post("/workspaces/preview")
async def preview_workspace(
    body: PreviewWorkspaceRequest,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    from account_factory.modes import ModeError

    try:
        return await preview(db, org_id, body)
    except ProvisioningRefused as error:
        raise HTTPException(403, str(error)) from None
    except ProvisioningUnavailable as error:
        raise HTTPException(503, str(error)) from None
    except (ModeError, ValueError, TypeError):
        raise HTTPException(422, "workspace preview inputs are invalid") from None


@router.post("/workspaces/adopt", response_model=WorkspaceResponse, status_code=201)
async def adopt_workspace(
    body: CreateWorkspaceRequest,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    from app.routers.workspaces import create_workspace

    if body.mode != "adopt" or not body.cluster_reference:
        raise HTTPException(422, "adoption requires an existing cluster and adopt mode")
    return await create_workspace(body, org_id, db)


async def operation_response(request, db, org_id, identity, *, by_request):
    from harness_jobs.identity import decode_payload, payload_digest

    composition = getattr(request.app.state, "trust_composition", None)
    if composition is None:
        raise HTTPException(503, "operation authority is unavailable")
    field = "idempotency_key" if by_request else "operation_id"
    try:
        async with composition.operation_connect() as connection:
            rows = await connection.fetch(
                f"SELECT * FROM harness_operations WHERE org_id=$1 AND {field}=$2 LIMIT 2",
                str(org_id),
                identity,
            )
            if len(rows) != 1:
                raise HTTPException(404, "operation not found")
            row = rows[0]
            principal = await GrantBackedAuthority(async_session_factory).resolve(
                org_id=str(org_id),
                workspace_id=row["workspace_id"],
                permission="workspace:provision",
            )
            if principal is None:
                raise HTTPException(403, "operation access refused")
            admitted = decode_payload(row["request_payload"])
            if payload_digest(admitted) != row["plan_digest"]:
                raise HTTPException(
                    503, "stored operation request could not be verified"
                )
            workspace = await db.scalar(
                select(Workspace).where(
                    Workspace.id == uuid.UUID(row["workspace_id"]),
                    Workspace.org_id == org_id,
                )
            )
            result = {
                "request_id": row["idempotency_key"],
                "provisioning_operation_id": row["operation_id"],
                "workspace_id": str(workspace.id) if workspace is not None else None,
                "state": row["state"],
                "version": row["version"],
                "phase": "execution"
                if workspace is not None
                else "workspace_registration",
                "reason": row.get("detail"),
                "observed_at": datetime.now(UTC),
                "retryable": False,
            }
        if "lifecycle_request" in admitted.parameters:
            # Optional history must never overwrite the queried admission's state.
            # Failure leaves recovery available but supplies no continuation proof.
            result["lifecycle_lineage"] = None
            result["applied_ownership"] = None
            if workspace is not None:
                from app.services.lifecycle_evidence import (
                    native_evidence,
                    workspace_pointer_matches,
                )

                try:
                    current_operation_id = workspace.provisioning_operation_id
                    lineage, ownership = await native_evidence(
                        composition,
                        org_id=str(org_id),
                        workspace_id=str(workspace.id),
                        root_operation_id=row["operation_id"],
                        current_operation_id=current_operation_id,
                    )
                    if await workspace_pointer_matches(
                        db,
                        org_id,
                        workspace.id,
                        row["idempotency_key"],
                        current_operation_id,
                    ):
                        result["lifecycle_lineage"] = lineage
                        result["applied_ownership"] = ownership
                except Exception:
                    pass
        return result
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "operation authority is unavailable") from None


@router.get("/operations/by-idempotency/{idempotency_key}")
async def recover_operation(
    idempotency_key: uuid.UUID,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await operation_response(
        request, db, org_id, str(idempotency_key), by_request=True
    )


@router.get("/operations/{operation_id}")
async def get_operation(
    operation_id: str,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await operation_response(request, db, org_id, operation_id, by_request=False)
