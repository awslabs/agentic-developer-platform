"""Capacity routes retain workspace scope and the original protected issue actor."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.database import get_session
from app.endpoint_inventory import DOMAIN_ROUTES, Scope
from app.middleware.auth import get_current_org
from app.models.capacity_request import CapacityAllocation, CapacityRequest
from app.models.organization import Organization
from app.models.workspace import Workspace
from app.routers import capacity_requests as routes
from app.services.issue_admission import candidate
from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable
from superplane_auth.policy import Permission
from tests.conftest import async_session_test


def parent_body():
    return {
        "request_id": str(uuid.uuid4()),
        "name": "model",
        "product_run_id": "original-run",
        "profile_ids": ["aws-spot", "nebius-ondemand"],
        "desired_nodes": 4,
        "model_options": {"model_name": "org/model", "replicas": 4},
        "max_cost_micros": 15000000,
        "deadline_utc": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }


@pytest.mark.parametrize(
    "action,method,suffix,expected",
    [
        ("preview", "POST", "/preview", 200),
        ("create", "POST", "", 201),
        ("allocate", "POST", "/{id}/allocations", 201),
        ("status", "GET", "/{id}", 200),
        ("workload", "GET", "/{id}/workload", 200),
        ("receipt", "POST", "/{id}/workload-receipt", 200),
    ],
)
async def test_capacity_routes_use_validated_workspace_and_original_service_contract(
    monkeypatch, action, method, suffix, expected
):
    org, workspace, parent = (uuid.uuid4() for _ in range(3))
    function = AsyncMock(return_value={"capacity_request_id": str(parent)})
    monkeypatch.setattr(
        routes, "service", lambda: SimpleNamespace(**{action: function})
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_org] = lambda: org
    app.dependency_overrides[get_session] = lambda: "same-session"
    body = parent_body()
    if action == "create":
        body.update(approval_id=str(uuid.uuid4()), plan_revision="a" * 64)
    if action == "allocate":
        body = {
            "operation_id": str(uuid.uuid4()),
            "profile_id": "aws-spot",
            "name": "child",
            "model_name": "org/model",
            "product_run_id": "original-run",
            "planning": {},
        }
    if action == "receipt":
        body = {
            "product_run_id": "original-run",
            "workload_sha256": "a" * 64,
            "objects": [
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "namespace": "example",
                    "name": "model",
                    "uid": None,
                    "manifest_sha256": "b" * 64,
                }
            ],
        }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.request(
            method,
            f"/workspaces/{workspace}/capacity-requests" + suffix.format(id=parent),
            **({"json": body} if method == "POST" else {}),
        )
    assert response.status_code == expected, response.text
    args = function.await_args.args
    assert args[1:4] == ("same-session", org, workspace)
    if "{id}" in suffix:
        assert args[4] == parent


@pytest.mark.parametrize(
    "exception,status",
    [
        (ProvisioningRefused("bounded refusal"), 409),
        (ProvisioningUnavailable("temporarily unavailable"), 503),
    ],
)
async def test_capacity_router_preserves_standard_refusal_and_unavailable_status(
    monkeypatch, exception, status
):
    function = AsyncMock(side_effect=exception)
    monkeypatch.setattr(routes, "service", lambda: SimpleNamespace(status=function))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_org] = uuid.uuid4
    app.dependency_overrides[get_session] = lambda: "session"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get(
            f"/workspaces/{uuid.uuid4()}/capacity-requests/{uuid.uuid4()}"
        )
    assert response.status_code == status


def test_all_capacity_routes_are_workspace_scoped_in_the_inventory():
    for route in routes.router.routes:
        for method in route.methods:
            assert DOMAIN_ROUTES[(method, route.path)] == (
                Scope.WORKSPACE,
                Permission.READ if method == "GET" else Permission.SPEND,
            )


async def test_capacity_routes_keep_the_existing_direct_execution_activation_gate(
    monkeypatch,
):
    from app import management
    from app.config import settings

    monkeypatch.setattr(management, "management_only", lambda: True)
    for route in routes.router.routes:
        method = next(iter(route.methods))
        request = Request(
            {
                "type": "http",
                "method": method,
                "path": route.path,
                "headers": [],
                "route": route,
            }
        )
        monkeypatch.setattr(settings, "superplane_direct_execution_enabled", False)
        with pytest.raises(HTTPException) as error:
            await management.enforce_management_surface(request)
        assert error.value.status_code == 503
        monkeypatch.setattr(settings, "superplane_direct_execution_enabled", True)
        await management.enforce_management_surface(request)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "foreign_run",
        "foreign_subject",
        "foreign_workspace",
        "query",
        "get_body",
        "wrong_method",
        "missing_planning",
        "body_run",
        "arbitrary_child_consent",
    ],
)
async def test_capacity_member_admission_is_bound_to_parent_actor_run_and_exact_route(
    fault,
):
    org, workspace, parent = (uuid.uuid4() for _ in range(3))
    async with async_session_test() as db:
        db.add(Organization(id=org, name="capacity-route", adp_org_id="tenant"))
        await db.flush()
        db.add(
            Workspace(
                id=workspace,
                org_id=org,
                name="example",
                status="registered",
                isolation_mode="dedicated",
            )
        )
        db.add(
            CapacityRequest(
                id=str(parent),
                org_id=str(org),
                workspace_id=str(uuid.uuid4())
                if fault == "foreign_workspace"
                else str(workspace),
                requester="foreign" if fault == "foreign_subject" else "human",
                product_run_id="foreign" if fault == "foreign_run" else "original-run",
                approval_id=str(uuid.uuid4()),
                request_payload="{}",
                plan_digest="a" * 64,
                strategy_json="{}",
                deadline=datetime.now(UTC) + timedelta(hours=1),
                desired_nodes=4,
                max_cost_micros=15000000,
            )
        )
        await db.commit()
        method = (
            "POST"
            if fault in {"missing_planning", "body_run", "wrong_method"}
            else "GET"
        )
        suffix = (
            "/allocations" if fault in {"missing_planning", "body_run"} else "/workload"
        )
        body = {"product_run_id": "foreign" if fault == "body_run" else "original-run"}
        if fault != "missing_planning":
            body["planning"] = {}
        raw = (
            json.dumps(body).encode()
            if method == "POST" or fault == "get_body"
            else b""
        )

        class Transport:
            async def post(self, path, payload, **kwargs):
                return {
                    "version": 1,
                    "subject": "human",
                    "user_id": "canonical-user",
                    "org_id": str(org),
                    "adp_org_id": "tenant",
                    "workspace_id": str(workspace),
                    "product_run_id": "original-run",
                    "request_sha256": payload["request_sha256"],
                }

        async def receive():
            return {"type": "http.request", "body": raw}

        request = Request(
            {
                "type": "http",
                "method": method,
                "scheme": "https",
                "server": ("test", 443),
                "path": f"/workspaces/{workspace}/capacity-requests/{parent}" + suffix,
                "query_string": b"other=scope" if fault == "query" else b"",
                "headers": [(b"x-adp-run-credential", b"run-proof")],
                "app": SimpleNamespace(
                    state=SimpleNamespace(
                        current_identity_reader=SimpleNamespace(transport=Transport())
                    )
                ),
            },
            receive,
        )
        consent = (
            {
                "provider": "nebius",
                "credential_id": str(uuid.uuid4()),
                "tenant_id": "tenant-12345678",
                "project_id": "project-12345678",
            }
            if fault == "arbitrary_child_consent"
            else None
        )
        if fault:
            with pytest.raises(HTTPException) as error:
                await candidate(request, db, compute_connection=consent)
            assert error.value.status_code == 403
        else:
            identity, _ = await candidate(request, db)
            assert identity.subject == "human"
            assert request.state.issue_admission["product_run_id"] == "original-run"


@pytest.mark.parametrize("member", [False, True])
async def test_parent_preview_needs_no_child_handoff_and_workload_rechecks_sealed_nebius_consent(
    member,
):
    from harness_jobs.identity import OperationRequest, encode_payload

    org, workspace, parent = (uuid.uuid4() for _ in range(3))
    descriptor = {
        "provider": "nebius",
        "credential_id": str(uuid.uuid4()),
        "tenant_id": "tenant-12345678",
        "project_id": "project-12345678",
    }
    async with async_session_test() as db:
        db.add(Organization(id=org, name="capacity-consent", adp_org_id="tenant"))
        await db.flush()
        db.add(
            Workspace(
                id=workspace,
                org_id=org,
                name="example",
                status="registered",
                isolation_mode="dedicated",
            )
        )
        db.add(
            CapacityRequest(
                id=str(parent),
                org_id=str(org),
                workspace_id=str(workspace),
                requester="human",
                product_run_id="original-run",
                approval_id=str(uuid.uuid4()),
                request_payload="{}",
                plan_digest="a" * 64,
                strategy_json="{}",
                deadline=datetime.now(UTC) + timedelta(hours=1),
                desired_nodes=4,
                max_cost_micros=15000000,
            )
        )
        await db.flush()
        if member:
            operation = OperationRequest(
                action="provision",
                idempotency_key=str(uuid.uuid4()),
                parameters={
                    "product_run_id": "original-run",
                    "registered_execution_mode": "issue-agent",
                    "registered_compute_connection": json.dumps(
                        descriptor, sort_keys=True, separators=(",", ":")
                    ),
                },
            )
            db.add(
                CapacityAllocation(
                    id=str(uuid.uuid4()),
                    capacity_request_id=str(parent),
                    org_id=str(org),
                    workspace_id=str(workspace),
                    requester="human",
                    request_id=str(uuid.uuid4()),
                    request_digest="b" * 64,
                    request_payload=encode_payload(operation),
                    body_json="{}",
                    input_digest="c" * 64,
                    profile_id="nebius",
                    deployment_id=str(uuid.uuid4()),
                    operation_id=operation.idempotency_key,
                    allocation_id=str(uuid.uuid4()),
                    cluster_name="sp-" + "a" * 32,
                    nodes=1,
                    cost_micros=1000000,
                    resource_units=1,
                    runtime_seconds=600,
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            )
        await db.commit()

        class Transport:
            async def post(self, path, payload, **kwargs):
                result = {
                    "version": 1,
                    "subject": "human",
                    "user_id": "canonical-user",
                    "org_id": str(org),
                    "adp_org_id": "tenant",
                    "workspace_id": str(workspace),
                    "product_run_id": "original-run",
                    "request_sha256": payload["request_sha256"],
                }
                if member and "compute_connection" in payload:
                    assert payload["compute_connection"] == descriptor
                    result["compute_connection"] = {
                        **descriptor,
                        "owner_user_id": "canonical-user",
                        "org_id": "tenant",
                    }
                return result

        raw = (
            b""
            if member
            else json.dumps(
                {"product_run_id": "original-run", "desired_nodes": 4}
            ).encode()
        )

        async def receive():
            return {"type": "http.request", "body": raw}

        path = f"/workspaces/{workspace}/capacity-requests/" + (
            f"{parent}/workload" if member else "preview"
        )
        request = Request(
            {
                "type": "http",
                "method": "GET" if member else "POST",
                "scheme": "https",
                "server": ("test", 443),
                "path": path,
                "query_string": b"",
                "headers": [(b"x-adp-run-credential", b"run-proof")],
                "app": SimpleNamespace(
                    state=SimpleNamespace(
                        current_identity_reader=SimpleNamespace(transport=Transport())
                    )
                ),
            },
            receive,
        )
        identity, _ = await candidate(
            request, db, compute_connection=descriptor if member else None
        )
        assert identity.subject == "human"
        if member:
            assert (
                request.state.issue_admission["compute_connection"]["credential_id"]
                == descriptor["credential_id"]
            )
            # The next child may be AWS. Rebinding clears the previous Nebius
            # consent before its own Context snapshots authenticated identity.
            await candidate(request, db, compute_connection=None)
            assert "compute_connection" not in request.state.issue_admission
            await candidate(request, db, compute_connection=descriptor)
            assert (
                request.state.issue_admission["compute_connection"]["credential_id"]
                == descriptor["credential_id"]
            )
