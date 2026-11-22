"""Superplane purpose uses Product ownership and the existing AWS session broker."""

# Imported fixtures intentionally share their names with test arguments.
# ruff: noqa: F811

import base64
import io
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError

from src.auth.middleware import get_current_user_context
from src.auth.superplane_aws_connection import SuperplaneTarget, verify_superplane_target
from tests.auth.test_product_aws import (  # noqa: F401
    ALICE,
    BOB,
    _moto_s3,
    app_and_client,
    in_db,
    load_credential,
    mock_sm,
    shared,
)

TARGET = {
    "region": "eu-west-1",
    "cluster_name": "example-cluster",
    "vpc_id": "vpc-00000000000000000",
    "cluster_security_group_id": "sg-00000000000000000",
    "connection_name": "example-connection",
}
TEMPLATE = Path(__file__).resolve().parents[3] / "domain-apps/superplane/infra/cluster-connectivity/aws_role_superplane_v1.yaml"


def start(client, **overrides):
    return client.post(
        "/auth/credentials/aws/connect",
        json={
            "nickname": "example",
            "account_id": "123456789012",
            "product_id": "product-a",
            "purpose": "superplane",
            "superplane_target": TARGET,
            **overrides,
        },
    )


def parameters(url):
    return {key[6:]: values[0] for key, values in parse_qs(urlsplit(url).fragment.split("?", 1)[1]).items() if key.startswith("param_")}


def test_setup_resume_and_download_preserve_target_and_trust(shared, mock_sm):
    app, client, _ = shared
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=os.environ["ADP_CFN_TEMPLATE_BUCKET"],
        Key="cfn-templates/aws_role_superplane_v1.yaml",
        Body=TEMPLATE.read_bytes(),
    )
    result = start(client)
    assert result.status_code == 201, result.text
    created = result.json()
    credential = load_credential(app, created["credential_id"])
    assert credential.product_id == "product-a" and credential.user_id is None
    assert credential.scopes["purpose"] == "superplane"
    for key, value in TARGET.items():
        assert credential.scopes[f"superplane_{key}"] == value
    secret = json.loads(mock_sm.get_secret(credential.secret_arn))
    assert secret["default_region"] == "eu-west-1"
    original = parameters(created["launch_url"])
    assert original["ClusterName"] == TARGET["cluster_name"]
    assert original["VpcId"] == TARGET["vpc_id"]
    assert original["ClusterSecurityGroupId"] == TARGET["cluster_security_group_id"]
    assert original["ConnectionName"] == TARGET["connection_name"]
    assert original["ProductId"] == "product-a" and original["TenantId"] == ALICE.org_id
    assert "AccessLevel" not in original and "UserSessionTag" not in original
    for _ in range(2):
        response = client.get(f"/auth/credentials/aws/{credential.id}/setup?product_id=product-a")
        assert response.status_code == 200, response.text
        setup = response.json()
        assert setup["region"] == "eu-west-1"
        assert "aws_role_superplane_v1.yaml" in setup["launch_url"]
        assert parameters(setup["launch_url"]) == original
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(setup["download_base64"]))) as bundle:
            assert bundle.read("template.yaml") == TEMPLATE.read_bytes()
            assert {item["ParameterKey"]: item["ParameterValue"] for item in json.loads(bundle.read("parameters.json"))} == original
            assert b"does not prove network" in bundle.read("README.md")


@pytest.mark.parametrize(
    "overrides",
    [
        {"product_id": None},
        {"superplane_target": None},
        {"purpose": "unknown"},
        {"purpose": "general"},
        {"permission_tier": "deploy"},
        {"superplane_target": {**TARGET, "cluster_name": "*"}},
        {"superplane_target": {**TARGET, "region": "us-gov-west-1"}},
        {"superplane_target": {**TARGET, "vpc_id": "vpc-*"}},
        {"superplane_target": {**TARGET, "extra": "not-allowed"}},
    ],
)
def test_invalid_scope_rejected_before_secret_write(shared, mock_sm, overrides):
    _, client, _ = shared
    assert start(client, **overrides).status_code == 422
    assert not mock_sm._secrets


def test_only_product_manager_can_create_or_resume(shared):
    app, client, _ = shared
    created = start(client).json()
    app.dependency_overrides[get_current_user_context] = lambda: BOB
    assert start(client, nickname="other").status_code == 403
    assert client.get(f"/auth/credentials/aws/{created['credential_id']}/setup?product_id=product-a").status_code == 403


@pytest.mark.parametrize("failure", [None, "superplane_target_mismatch", "superplane_target_unavailable"])
def test_verification_gates_existing_session_broker(shared, monkeypatch, failure):
    app, client, _ = shared

    def probe(assumed, scopes, account):
        assert assumed.access_key_id == "temporary-access"
        assert SuperplaneTarget.from_scopes(scopes).region == TARGET["region"]
        assert account == "123456789012"
        return failure

    monkeypatch.setattr("src.auth.aws_connect_routes.verify_superplane_target", probe)
    created = start(client).json()
    response = client.post("/auth/credentials/aws/verify", json={"credential_id": created["credential_id"], "product_id": "product-a"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ("failed" if failure else "verified")
    credential = load_credential(app, created["credential_id"])
    assert bool(credential.aws_verified_binding) is (failure is None)
    session = client.post(f"/auth/credentials/aws/product/product-a/connections/{credential.id}/session", json={})
    if failure:
        assert response.json()["reason"] == failure
        assert session.status_code != 200
    else:
        assert session.status_code == 200, session.text
        assert session.json()["access_key_id"] == "temporary-access"


@pytest.mark.parametrize(
    "change, expected",
    [
        ({}, None),
        ({"status": "UPDATING"}, "superplane_target_not_ready"),
        ({"arn": "arn:aws:eks:eu-west-1:000000000000:cluster/example-cluster"}, "superplane_target_mismatch"),
        ({"resourcesVpcConfig": {}}, "superplane_target_mismatch"),
        ({"error": True}, "superplane_target_unavailable"),
    ],
)
def test_target_check_uses_only_broker_credentials(monkeypatch, change, expected):
    cluster = {
        "name": TARGET["cluster_name"],
        "arn": f"arn:aws:eks:eu-west-1:123456789012:cluster/{TARGET['cluster_name']}",
        "status": "ACTIVE",
        "resourcesVpcConfig": {
            "vpcId": TARGET["vpc_id"],
            "clusterSecurityGroupId": TARGET["cluster_security_group_id"],
            "endpointPrivateAccess": True,
        },
        **change,
    }

    def client(service, **kwargs):
        assert service == "eks"
        assert kwargs["region_name"] == "eu-west-1"
        assert kwargs["aws_access_key_id"] == "temporary"
        assert kwargs["aws_secret_access_key"] == "secret"
        assert kwargs["aws_session_token"] == "token"

        def describe_cluster(**request):
            assert request == {"name": TARGET["cluster_name"]}
            if change.get("error"):
                raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "DescribeCluster")
            return {"cluster": cluster}

        return SimpleNamespace(describe_cluster=describe_cluster)

    monkeypatch.setattr("src.auth.superplane_aws_connection.boto3.client", client)
    assumed = SimpleNamespace(access_key_id="temporary", secret_access_key="secret", session_token="token")
    assert verify_superplane_target(assumed, {f"superplane_{k}": v for k, v in TARGET.items()}, "123456789012") == expected


def test_template_keeps_product_trust_and_scoped_network_permissions():
    template = yaml.safe_load(TEMPLATE.read_text())
    role = template["Resources"]["ProductRole"]["Properties"]
    assert "ManagedPolicyArns" not in role
    conditional = role["AssumeRolePolicyDocument"]["Fn::If"]
    assert conditional[0] == "SkyPilotEnabled"
    assert template["Parameters"]["SkyPilotOidcIssuer"]["Default"] == ""
    trust = conditional[2]["Statement"][0]["Condition"]["StringEquals"]
    assert trust == {
        "aws:PrincipalArn": {"Ref": "GatewayRolePrincipal"},
        "sts:ExternalId": {"Ref": "ExternalId"},
        "aws:RequestTag/adp:tenant_id": {"Ref": "TenantId"},
        "aws:RequestTag/adp:product_id": {"Ref": "ProductId"},
    }
    statements = {item["Sid"]: item for item in role["Policies"][0]["PolicyDocument"]["Statement"]}
    actions = {action for item in statements.values() for action in ([item["Action"]] if isinstance(item["Action"], str) else item["Action"])}
    assert not any(action.startswith("iam:") or action in {"*", "ec2:RunInstances", "eks:CreateAccessEntry"} for action in actions)
    assert statements["DescribeSelectedCluster"]["Resource"]["Fn::Sub"].endswith("cluster/${ClusterName}")
    assert statements["ClusterIngress"]["Resource"]["Fn::Sub"].endswith("security-group/${ClusterSecurityGroupId}")
    assert statements["CreateGatewayInSelectedVpc"]["Condition"]["StringEquals"]["vpc-lattice:VpcId"] == {"Ref": "VpcId"}
    assert statements["ManageTaggedShares"]["Condition"]["ForAllValues:StringEquals"]["ram:RequestedPrincipals"] == [{"Ref": "GatewayAccountId"}]
    assert statements["CreateTaggedNetworkRules"]["Condition"]["StringEquals"]["aws:RequestTag/Connection"] == {"Ref": "ConnectionName"}


def test_changed_target_invalidates_verified_session(shared, monkeypatch):
    from src.shared.models.vault import UserCredential
    from tests.auth.test_product_aws import in_db

    app, client, _ = shared
    monkeypatch.setattr("src.auth.aws_connect_routes.verify_superplane_target", lambda *args: None)
    credential_id = start(client).json()["credential_id"]
    assert (
        client.post("/auth/credentials/aws/verify", json={"credential_id": credential_id, "product_id": "product-a"}).json()["status"] == "verified"
    )

    async def change_target(db):
        row = await db.get(UserCredential, credential_id)
        row.scopes = {**row.scopes, "superplane_cluster_name": "other-cluster"}

    in_db(app, change_target)
    response = client.post(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/session", json={})
    assert response.status_code != 200


def test_optional_skypilot_trust_is_one_exact_service_account():
    import json

    template = yaml.safe_load(TEMPLATE.read_text())
    policy = template["Resources"]["ProductRole"]["Properties"]["AssumeRolePolicyDocument"]["Fn::If"]
    expanded = json.loads(policy[1]["Fn::Sub"])
    assert len(expanded["Statement"]) == 3
    sky = expanded["Statement"][-1]
    assert sky == {
        "Effect": "Allow",
        "Action": "sts:AssumeRoleWithWebIdentity",
        "Principal": {"Federated": "arn:${AWS::Partition}:iam::${AWS::AccountId}:oidc-provider/${SkyPilotOidcIssuer}"},
        "Condition": {
            "StringEquals": {
                "${SkyPilotOidcIssuer}:aud": "sts.amazonaws.com",
                "${SkyPilotOidcIssuer}:sub": "system:serviceaccount:${SkyPilotNamespace}:skypilot-api",
            }
        },
    }
    # Gateway ExternalId and Product tagging are still required on the original path.
    assert expanded["Statement"][0]["Condition"]["StringEquals"]["sts:ExternalId"] == "${ExternalId}"
    assert expanded["Statement"][1]["Action"] == "sts:TagSession"
