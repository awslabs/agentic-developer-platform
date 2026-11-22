"""Registered assignments retain Product broker authority at every preflight."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from botocore.credentials import Credentials
from harness_jobs.identity import (
    OperationRefused,
    OperationRequest,
    encode_payload,
    payload_digest,
)
import httpx
import pytest

from superplane_executor.authority import GatewayAuthority, VerifiedOperation


@pytest.mark.parametrize("kind", ["registered", "lifecycle", "legacy"])
@pytest.mark.parametrize("answer", ["approved", "denied", "missing", "forbidden"])
async def test_assignment_preflight_uses_original_authority_without_fallback(
    tmp_path, kind, answer
):
    parameters = {
        "credential_id": "credential",
        "credential_service": "aws",
        "credential_label": "provider",
        "provider": "aws",
        "provider_account_id": "123456789012",
    }
    if kind == "registered":
        # Registered controller work has no lifecycle_request and is not lifecycle mode.
        parameters["product_run_id"] = "registered-product-run"
        parameters["registered_spot"] = "true"
    if kind == "lifecycle":
        parameters["lifecycle_request"] = json.dumps({"region": "us-west-2"})
    request = OperationRequest(
        action="provision", idempotency_key="approved", parameters=parameters
    )
    operation = VerifiedOperation(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                operation_id="operation",
                attempt_id="attempt",
                org_id="domain-org",
                workspace_id="workspace",
                holder="holder#1",
            )
        ),
        job_id="job",
        plan_digest=payload_digest(request),
        request_payload=encode_payload(request),
        reservation_state="confirmed",
        max_resource_units=1,
        max_runtime_seconds=3600,
        max_cost_micros=1000000,
    )
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("signed-run-token")
    workload.write_text("bound-pod-token")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    calls = []

    def transport(req):
        calls.append(req)
        assert req.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert req.headers["X-Adp-Run-Credential"] == "signed-run-token"
        assert req.headers["X-Adp-Workload-Token"] == "bound-pod-token"
        expected_path = (
            "/internal/v1/credential-delivery/preflight"
            if kind == "legacy"
            else "/internal/v1/controller-execution/provider-preflight"
        )
        assert req.url.path == expected_path
        if kind == "legacy":
            assert json.loads(req.content) == authority.credential_request(operation)
        else:
            body = {"operation_id": "operation"}
            if kind == "lifecycle":
                body["region"] = "us-west-2"
            assert json.loads(req.content) == body
        if answer == "forbidden":
            return httpx.Response(403, json={"detail": "denied"})
        body = {} if answer == "missing" else {"admits_work": answer == "approved"}
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        authority.brokered_provider = kind == "lifecycle"
        if answer == "approved":
            await authority.preflight(operation)
        else:
            with pytest.raises(OperationRefused):
                await authority.preflight(operation)
    assert len(calls) == 1
