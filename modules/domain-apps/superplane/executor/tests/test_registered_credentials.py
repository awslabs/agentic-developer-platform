"""Product sessions reach only the immutable registered EKS incarnation."""

import base64
import json
import ssl
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor import registered_credentials
from superplane_executor.provider import Provider
from superplane_executor.workspace import Workspace


@pytest.fixture(params=[True, False], ids=["spot", "on-demand"])
def inputs(request):
    account = "123456789012"
    binding = {
        "aws_account_id": account,
        "region": "us-east-1",
        "cluster_arn": f"arn:aws:eks:us-east-1:{account}:cluster/existing",
        "endpoint": "https://target.example.test",
        "namespace": "inference",
        "namespace_uid": "namespace-uid",
        "cluster_created_at": "2026-01-01T00:00:00+00:00",
        "product_id": "product",
        "project_id": "project",
        "credential_reference_id": "connection",
        "role_arn": f"arn:aws:iam::{account}:role/provider",
    }
    target = {**binding, "registered_binding": dict(binding)}
    operation = SimpleNamespace(
        request=SimpleNamespace(
            parameters={
                "registered_spot": "true" if request.param else "false",
                "provider": "aws",
                "registered_execution_mode": "issue-agent",
                "registered_bootstrap": "skypilot-hybrid",
                "controller_plan": json.dumps(
                    {
                        "version": 4,
                        "aws_native_placement": {"version": 1, "spot": request.param},
                    }
                ),
            }
        )
    )
    certificate = ssl.DER_cert_to_PEM_cert(
        ssl.create_default_context().get_ca_certs(binary_form=True)[0]
    )
    cluster = {
        "arn": binding["cluster_arn"],
        "endpoint": binding["endpoint"],
        "status": "ACTIVE",
        "createdAt": datetime(2026, 1, 1, tzinfo=UTC),
        "certificateAuthority": {
            "data": base64.b64encode(certificate.encode()).decode()
        },
    }
    return operation, target, cluster


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [None, "role", "endpoint", "recreated", "namespace", "management", "no-authority"],
)
async def test_registered_kubernetes_uses_delivered_session_and_pinned_cluster(
    inputs, monkeypatch, fault
):
    from superplane_bootstrap import closed_cleanup_kube

    operation, target, cluster = inputs
    session = Mock(_superplane_role_arn=target["role_arn"])
    session.client.return_value.describe_cluster.return_value = {"cluster": cluster}
    fetch = AsyncMock(return_value=session)
    monkeypatch.setattr(registered_credentials, "session_for", fetch)
    token = Mock(return_value="short-lived-token")
    monkeypatch.setattr(closed_cleanup_kube, "token", token)
    authority = object()
    management = "https://management.example.test"
    if fault == "role":
        session._superplane_role_arn += "-other"
    elif fault == "endpoint":
        cluster["endpoint"] = "https://other.example.test"
    elif fault == "recreated":
        cluster["createdAt"] = datetime(2026, 1, 2, tzinfo=UTC)
    elif fault == "namespace":
        target["namespace"] = "foreign"
    elif fault == "management":
        management = target["endpoint"]
    elif fault == "no-authority":
        authority = None
    if fault:
        with pytest.raises(OperationRefused):
            await registered_credentials.credentials(
                authority, operation, target, management
            )
        token.assert_not_called()
    else:
        bearer, tls = await registered_credentials.credentials(
            authority, operation, target, management
        )
        assert bearer == "short-lived-token"
        assert tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname
        fetch.assert_awaited_once_with(authority, operation, "us-east-1")
        assert token.call_args.args[0] is session
        session.client.assert_called_once_with("eks", region_name="us-east-1")


@pytest.mark.asyncio
async def test_registered_provider_never_uses_ambient_assume_role(inputs, monkeypatch):
    from superplane_executor import provider_session

    operation, target, _ = inputs
    session = Mock(_superplane_role_arn=target["role_arn"])
    fetch = AsyncMock(return_value=session)
    monkeypatch.setattr(provider_session, "session_for", fetch)
    ambient = Mock()
    provider = Provider(
        sky=None, workspace=None, domain_pool=None, execution_pool=None, session=ambient
    )
    authority = object()
    provider.registry = SimpleNamespace(authority=authority)
    plan = SimpleNamespace(
        cluster_region="us-east-1",
        data={"provider_account_id": target["aws_account_id"]},
    )
    assert await provider.session_for(operation, plan) == (session, target["role_arn"])
    fetch.assert_awaited_once_with(authority, operation, "us-east-1")
    ambient.client.assert_not_called()


@pytest.mark.asyncio
async def test_registered_workspace_does_not_fall_back_to_projected_credentials(
    inputs, tmp_path, monkeypatch
):
    operation, target, _ = inputs
    workspace = Workspace(
        tmp_path, "https://management.example.test", authority=object()
    )
    old = Mock(side_effect=AssertionError("must not read projected credentials"))
    monkeypatch.setattr(workspace, "credentials", old)
    fetch = AsyncMock(side_effect=OperationRefused("delivery unavailable"))
    monkeypatch.setattr(registered_credentials, "credentials", fetch)
    with pytest.raises(OperationRefused):
        await workspace.request(
            operation, target, "GET", "/api/v1/namespaces/inference"
        )
    old.assert_not_called()
