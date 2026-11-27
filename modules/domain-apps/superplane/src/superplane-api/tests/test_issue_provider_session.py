"""The direct API adapter uses original issue proof and refuses other AWS targets."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from botocore.credentials import Credentials
from fastapi import HTTPException
from starlette.datastructures import Headers

from app.adapters.issue_provider_session import aws_session
from app.adapters.operation_dispatch import ProducerTransport


@pytest.mark.parametrize("fault", [None, "broker_scope", "wrong_account", "wrong_role", "expired", "missing_proof"])
async def test_existing_broker_session_preserves_issue_and_checks_sts(monkeypatch, fault):
    calls = []
    account = "123456789012"
    role = f"arn:aws:iam::{account}:role/registered-cluster"

    def upstream(request):
        calls.append(request)
        if fault == "broker_scope":
            return httpx.Response(403, json={"detail": "credential:assume-role required"})
        return httpx.Response(200, json={
            "access_key_id": "temporary-key", "secret_access_key": "temporary-secret",
            "session_token": "temporary-session",
            "expiration": (datetime.now(UTC) + timedelta(seconds=-60 if fault == "expired" else 900)).isoformat(),
        })

    session = Mock()
    session.client.return_value.get_caller_identity.return_value = {
        "Account": "999999999999" if fault == "wrong_account" else account,
        "Arn": f"arn:aws:sts::{account}:assumed-role/" + ("other" if fault == "wrong_role" else "registered-cluster") + "/session",
    }
    create_session = Mock(return_value=session)
    monkeypatch.setattr("app.adapters.issue_provider_session.boto3.Session", create_session)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        transport = ProducerTransport(
            "https://gateway.example/api", "us-east-1", client=client,
            session=SimpleNamespace(get_credentials=lambda: Credentials("api-key", "api-secret")),
        )
        request = SimpleNamespace(
            state=SimpleNamespace(issue_admission={"user_id": "owner", "product_run_id": "original-run"}),
            app=SimpleNamespace(state=SimpleNamespace(current_identity_reader=SimpleNamespace(transport=transport))),
            headers=Headers({"X-Adp-Run-Credential": "original-run-proof", **({} if fault == "missing_proof" else {"X-Adp-Workload-Token": "original-pod-proof"})}),
        )
        if fault:
            with pytest.raises(HTTPException) as error:
                await aws_session(request, "connection-id", account, "us-east-1", role)
            assert error.value.status_code == 403
        else:
            returned = await aws_session(request, "connection-id", account, "us-east-1", role)
            assert returned is session and returned._superplane_role_arn == role
    if fault == "missing_proof":
        assert not calls
    else:
        assert len(calls) == 1
        call = calls[0]
        assert call.url.path == "/api/internal/v1/credential-assume-role"
        assert call.headers["x-adp-run-credential"] == "original-run-proof"
        assert call.headers["x-adp-workload-token"] == "original-pod-proof"
        assert "Credential=api-key/" in call.headers["authorization"]
        assert "x-adp-run-credential" in call.headers["authorization"]
        body = json.loads(call.content)
        assert body["credential_id"] == "connection-id"
        assert body["user_id"] == "owner"
        assert body["invocation_id"] == body["task_id"] == "original-run"
    if fault in {"broker_scope", "missing_proof", "expired"}:
        create_session.assert_not_called()
