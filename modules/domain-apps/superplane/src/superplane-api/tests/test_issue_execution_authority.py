"""Original issue credentials cannot observe or execute another run's deployment."""

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from harness_jobs.identity import OperationRequest, encode_payload
from starlette.requests import Request

from app.models.cluster import Cluster
from app.models.deployment import Deployment
from app.models.organization import Organization
from app.models.workspace import Workspace
from app.services.issue_admission import candidate
from tests.conftest import async_session_test


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "other_run",
        "other_workspace",
        "missing",
        "arbitrary_action",
        "extra_body",
        "query",
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("action", ["launch", "heartbeat"])
async def test_issue_execution_is_scoped_to_stored_original_run(fault, method, action):
    org, workspace, other_workspace, cluster, deployment = (
        uuid.uuid4() for _ in range(5)
    )
    async with async_session_test() as db:
        db.add(Organization(id=org, name="issue-test", adp_org_id="tenant"))
        await db.flush()
        db.add_all(
            [
                Workspace(
                    id=identifier,
                    org_id=org,
                    name=str(identifier),
                    status="Ready",
                    isolation_mode="dedicated",
                )
                for identifier in (workspace, other_workspace)
            ]
        )
        db.add(Cluster(id=cluster, org_id=org, name="target"))
        await db.flush()
        if fault != "missing":
            db.add(
                Deployment(
                    id=deployment,
                    org_id=org,
                    workspace_id=other_workspace
                    if fault == "other_workspace"
                    else workspace,
                    cluster_id=cluster,
                    name="owned",
                    controller_request_payload=encode_payload(
                        OperationRequest(
                            action="provision",
                            idempotency_key=str(uuid.uuid4()),
                            parameters={
                                "product_run_id": "other-run"
                                if fault == "other_run"
                                else "original-run"
                            },
                        )
                    ),
                )
            )
        await db.commit()

        class Transport:
            async def post(self, route, payload, **kwargs):
                assert route == "/issue-admission"
                assert payload["run_credential"] == "run-proof"
                assert payload["workload_token"] == "pod-proof"
                return {
                    "version": 1,
                    "subject": "human",
                    "user_id": "canonical-owner",
                    "adp_org_id": "tenant",
                    "org_id": str(org),
                    "workspace_id": str(workspace),
                    "product_run_id": "original-run",
                    "request_sha256": payload["request_sha256"],
                }

        body = {"action": "arbitrary" if fault == "arbitrary_action" else action}
        if action == "heartbeat":
            body["operation_id"] = str(uuid.uuid4())
        if fault == "extra_body":
            body["task"] = {"resources": "unapproved"}
        raw = json.dumps(body).encode()

        async def receive():
            return {"type": "http.request", "body": raw}

        request = Request(
            {
                "type": "http",
                "method": method,
                "scheme": "https",
                "server": ("test", 443),
                "path": f"/workspaces/{workspace}/deployments/{deployment}/execution",
                "query_string": b"target=other" if fault == "query" else b"",
                "headers": [
                    (b"x-adp-run-credential", b"run-proof"),
                    (b"x-adp-workload-token", b"pod-proof"),
                ],
                "app": SimpleNamespace(
                    state=SimpleNamespace(
                        current_identity_reader=SimpleNamespace(transport=Transport())
                    )
                ),
            },
            receive,
        )
        denied = (
            fault in {"other_run", "other_workspace", "missing", "query"}
            or method == "POST"
            and fault in {"arbitrary_action", "extra_body"}
        )
        if denied:
            with pytest.raises(HTTPException) as error:
                await candidate(request, db)
            assert error.value.status_code == 403
        else:
            caller, _ = await candidate(request, db)
            assert caller.subject == "human"
            assert request.state.issue_admission["product_run_id"] == "original-run"


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "credential_id",
        "tenant_id",
        "project_id",
        "owner_user_id",
        "org_id",
        "missing",
        "extra",
        "revoked",
    ],
)
async def test_compute_consent_rechecked_against_sealed_original_operation(fault):
    from app.adapters.operation_dispatch import ProducerRefusedError

    org, workspace, deployment, credential = (str(uuid.uuid4()) for _ in range(4))
    descriptor = {
        "provider": "nebius",
        "credential_id": credential,
        "tenant_id": "tenant-abcdefgh",
        "project_id": "project-abcdefgh",
    }
    encoded = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    original = OperationRequest(
        action="provision",
        idempotency_key=str(uuid.uuid4()),
        parameters={
            "product_run_id": "original-run",
            "registered_execution_mode": "issue-agent",
            "registered_compute_connection": encoded,
        },
    )

    class DB:
        async def execute(self, statement):
            return SimpleNamespace(one_or_none=lambda: (uuid.UUID(org), "adp-tenant"))

        async def scalar(self, statement):
            return SimpleNamespace(controller_request_payload=encode_payload(original))

    class Transport:
        calls = 0

        async def post(self, route, payload, **kwargs):
            self.calls += 1
            assert payload["compute_connection"] == descriptor
            proof = {
                **descriptor,
                "owner_user_id": "canonical-owner",
                "org_id": "adp-tenant",
            }
            if self.calls == 2:
                if fault == "revoked":
                    raise ProducerRefusedError("consent revoked")
                if fault in proof:
                    proof[fault] = "different"
                if fault == "extra":
                    proof["unexpected"] = "value"
            result = {
                "version": 1,
                "subject": "human",
                "user_id": "canonical-owner",
                "adp_org_id": "adp-tenant",
                "org_id": org,
                "workspace_id": workspace,
                "product_run_id": "original-run",
                "request_sha256": payload["request_sha256"],
                "compute_connection": proof,
            }
            if self.calls == 2 and fault == "missing":
                del result["compute_connection"]
            return result

    transport = Transport()

    async def receive():
        return {"type": "http.request", "body": b""}

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "server": ("test", 443),
            "path": f"/workspaces/{workspace}/deployments/{deployment}/execution",
            "query_string": b"",
            "headers": [],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    current_identity_reader=SimpleNamespace(transport=transport)
                )
            ),
        },
        receive,
    )
    await candidate(request, DB())
    assert (
        request.state.issue_admission["compute_connection"]["owner_user_id"]
        == "canonical-owner"
    )
    if fault:
        with pytest.raises(HTTPException) as error:
            await candidate(request, DB())
        assert error.value.status_code == 403
    else:
        await candidate(request, DB())
    assert transport.calls == 2


@pytest.mark.parametrize(
    "fault", ["unknown", "null", "noncanonical", "duplicate", "not_direct"]
)
def test_compute_connection_rejects_ambiguous_or_unapproved_descriptor(fault):
    from app.services.compute_connection import from_operation

    descriptor = {
        "provider": "nebius",
        "credential_id": str(uuid.uuid4()),
        "tenant_id": "tenant-abcdefgh",
        "project_id": "project-abcdefgh",
    }
    if fault == "unknown":
        descriptor["role"] = "untrusted"
    encoded = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    if fault == "null":
        encoded = "null"
    if fault == "noncanonical":
        encoded = json.dumps(descriptor)
    if fault == "duplicate":
        encoded = encoded[:-1] + ',"provider":"nebius"}'
    parameters = {
        "registered_compute_connection": encoded,
        "registered_execution_mode": "issue-agent",
    }
    if fault == "not_direct":
        del parameters["registered_execution_mode"]
    with pytest.raises(HTTPException) as error:
        from_operation(OperationRequest("provision", str(uuid.uuid4()), parameters))
    assert error.value.status_code == 403
