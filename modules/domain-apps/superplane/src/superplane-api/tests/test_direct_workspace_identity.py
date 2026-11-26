"""Direct launch attests its projected namespace token without fleet authority."""

import base64
import json
import ssl
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness_jobs.identity import OperationRefused

from app.services.direct_execution import IssueWorkspace
from app.config import settings

REVIEW = "/apis/authentication.k8s.io/v1/selfsubjectreviews"
BODY = {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}


@pytest.fixture
def member(tmp_path, monkeypatch):
    arn = "arn:aws:eks:us-east-1:123456789012:cluster/platform"
    metadata = {
        "org_id": "org-a",
        "workspace_id": "workspace-a",
        "cluster_id": "cluster-a",
        "cluster_arn": arn,
        "namespace": "sp-workspace-a",
        "namespace_uid": "ns-a",
        "generation": "a" * 64,
        "revision": 1,
        "scope": "mutator",
        "service_account_uid": "sa-a",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    }
    target = {
        "cluster_id": metadata["cluster_id"],
        "cluster_arn": arn,
        "namespace": metadata["namespace"],
        "endpoint": "https://management.example",
        "platform_eligible": True,
        "membership_credential": deepcopy(metadata),
    }
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(org_id="org-a", workspace_id="workspace-a")
        ),
        request=SimpleNamespace(
            parameters={
                "provider": "nebius",
                "registered_spot": "false",
                "registered_execution_mode": "issue-agent",
                "registered_bootstrap": "skypilot-hybrid",
                "controller_plan": '{"version":5}',
                "registered_compute_connection": "bound",
            }
        ),
    )
    context = SimpleNamespace(target=target, verify=AsyncMock(), session=AsyncMock())
    ca = ssl.DER_cert_to_PEM_cert(
        ssl.create_default_context().get_ca_certs(binary_form=True)[0]
    )
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": arn,
        "clusters": [
            {
                "name": "target",
                "cluster": {
                    "server": target["endpoint"],
                    "certificate-authority-data": base64.b64encode(
                        ca.encode()
                    ).decode(),
                },
            }
        ],
        "contexts": [
            {
                "name": arn,
                "context": {
                    "cluster": "target",
                    "user": "member",
                    "namespace": target["namespace"],
                },
            }
        ],
        "users": [{"name": "member", "user": {"token": "fixture-member-token"}}],
        "extensions": [{"name": "superplane.aws-e/membership", "extension": metadata}],
    }
    credential = tmp_path / "workspace-a.kubeconfig"
    credential.write_text(json.dumps(config))
    monkeypatch.setattr(settings, "superplane_workspace_credentials_dir", str(tmp_path))
    monkeypatch.setattr(
        settings, "superplane_management_api_server", target["endpoint"]
    )
    calls = []
    response = {
        "status": {
            "userInfo": {
                "uid": "sa-a",
                "username": "system:serviceaccount:sp-workspace-a:sp-mutator-"
                + "a" * 24
                + "-1",
            }
        }
    }
    real_client = httpx.AsyncClient

    def transport(request):
        calls.append(request)
        assert request.url.path == REVIEW
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer fixture-member-token"
        assert json.loads(request.content) == BODY
        return httpx.Response(201, json=response)

    def client(**kwargs):
        assert kwargs["verify"].verify_mode == ssl.CERT_REQUIRED
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real_client(**kwargs, transport=httpx.MockTransport(transport))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return SimpleNamespace(
        workspace=IssueWorkspace(context),
        context=context,
        operation=operation,
        target=target,
        calls=calls,
        response=response,
        credential=credential,
        config=config,
    )


@pytest.mark.asyncio
async def test_direct_launch_namespace_verification_attests_current_member(member):
    # Exercise the same inherited Workspace.verify -> IssueWorkspace.request ->
    # Workspace.credentials/HTTP chain that launch executes before SkyPilot.
    await member.workspace.verify(member.operation, member.target)
    assert len(member.calls) == 1
    member.context.verify.assert_awaited_once()
    member.context.session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("uid", "replacement-sa"),
        ("username", "system:serviceaccount:other:sp-mutator-" + "a" * 24 + "-1"),
    ],
)
async def test_server_must_attest_original_namespace_member(member, field, value):
    member.response["status"]["userInfo"][field] = value
    with pytest.raises(OperationRefused, match="identity"):
        await member.workspace.verify(member.operation, member.target)
    assert len(member.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["expired", "wrong-namespace", "wrong-workspace", "ineligible", "revoked"]
)
async def test_identity_review_retains_current_credential_binding(member, change):
    if change == "expired":
        expiry = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        member.target["membership_credential"]["expires_at"] = expiry
        member.config["extensions"][0]["extension"]["expires_at"] = expiry
        member.credential.write_text(json.dumps(member.config))
    elif change == "ineligible":
        member.target["platform_eligible"] = False
    elif change == "revoked":
        member.context.verify.side_effect = OperationRefused("current run revoked")
    else:
        member.target["membership_credential"][
            "namespace" if change == "wrong-namespace" else "workspace_id"
        ] = "other"
    with pytest.raises(OperationRefused):
        await member.workspace.verify(member.operation, member.target)
    assert member.calls == []
    member.context.session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body,headers",
    [
        ("POST", "/api/v1/namespaces", {"metadata": {"name": "other"}}, None),
        ("POST", "/apis/authentication.k8s.io/v1/tokenreviews", BODY, None),
        ("POST", REVIEW + "?extra=1", BODY, None),
        ("POST", REVIEW, {**BODY, "spec": {"user": "admin"}}, None),
        ("POST", REVIEW, BODY, {"Impersonate-User": "admin"}),
        ("PATCH", "/api/v1/nodes/platform-node", {}, None),
        ("DELETE", "/api/v1/nodes/platform-node", None, None),
        ("GET", "/api/v1/namespaces/other", None, None),
    ],
)
async def test_identity_review_does_not_open_kubernetes_mutations(
    member, method, path, body, headers
):
    with pytest.raises(OperationRefused):
        await member.workspace.request(
            member.operation, member.target, method, path, body=body, headers=headers
        )
    assert member.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unregistered", "foreign-target"])
async def test_review_exception_requires_exact_current_member_target(member, change):
    target = deepcopy(member.target)
    if change == "unregistered":
        target.pop("membership_credential")
    else:
        target["endpoint"] = "https://other.example"
    with pytest.raises(OperationRefused):
        await member.workspace.request(
            member.operation, target, "POST", REVIEW, body=BODY
        )
    assert member.calls == []
