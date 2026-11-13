"""Use actual SDK signing to prove the target region is independent of IRSA."""

import base64
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.stub import Stubber

from workspace_provisioning.dedicated_readers.transports import Issuer


@pytest.mark.parametrize("explicit_region", [None, "us-west-2"])
def test_metadata_and_eks_token_use_workspace_region(
    monkeypatch, tmp_path, explicit_region
):
    management_region = "us-east-1"
    region = explicit_region or management_region
    account = "111122223333"
    role_id = "AROA" + "A" * 17
    role = f"arn:aws:iam::{account}:role/installed-reader"
    workspace = "22222222-2222-4222-8222-222222222222"
    selected = {
        "workspace_id": workspace,
        "cluster_name": "workspace",
        "cluster_arn": f"arn:aws:eks:{region}:{account}:cluster/workspace",
        "endpoint": f"https://ABC.gr7.{region}.eks.amazonaws.com",
        "certificate_authority_data": base64.b64encode(b"public-ca").decode(),
        "access_entry_arn": f"arn:aws:eks:{region}:{account}:access-entry/workspace/role/{account}/installed-reader/entry",
    }
    if explicit_region:
        selected["region"] = explicit_region
    source = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        aws_session_token="testing",
        region_name=management_region,
    )
    original_client = source.client
    sts = original_client("sts", region_name=management_region)
    regional_sts = original_client("sts", region_name=region)
    eks = original_client("eks", region_name=region)
    calls = []

    def client(service, **kwargs):
        calls.append((service, kwargs.get("region_name")))
        if service == "eks":
            assert kwargs["region_name"] == region
            return eks
        assert service == "sts"
        if kwargs:
            assert kwargs["region_name"] == region
            return regional_sts
        return sts

    monkeypatch.setattr(source, "client", client)
    issuer = object.__new__(Issuer)
    issuer.source = source
    issuer.config = {
        "region": management_region,
        "account_id": account,
        "role_arn": role,
        "role_id": role_id,
    }
    with Stubber(sts) as identity, Stubber(eks) as metadata:
        identity.add_response(
            "get_caller_identity",
            {
                "Account": account,
                "UserId": role_id + ":reader",
                "Arn": f"arn:aws:sts::{account}:assumed-role/installed-reader/reader",
            },
            {},
        )
        metadata.add_response(
            "describe_cluster",
            {
                "cluster": {
                    "name": "workspace",
                    "status": "ACTIVE",
                    "arn": selected["cluster_arn"],
                    "endpoint": selected["endpoint"],
                    "certificateAuthority": {
                        "data": selected["certificate_authority_data"]
                    },
                }
            },
            {"name": "workspace"},
        )
        access_args = {"clusterName": "workspace", "principalArn": role}
        metadata.add_response(
            "describe_access_entry",
            {
                "accessEntry": {
                    "accessEntryArn": selected["access_entry_arn"],
                    "principalArn": role,
                    "type": "STANDARD",
                    "username": f"superplane:reader:{workspace}:{{{{SessionName}}}}",
                    "kubernetesGroups": [f"superplane:reader:{workspace}"],
                }
            },
            access_args,
        )
        metadata.add_response(
            "list_associated_access_policies",
            {"associatedAccessPolicies": []},
            access_args,
        )
        with issuer.client(selected, tmp_path) as kube:
            raw = kube.configuration.api_key["authorization"].removeprefix(
                "k8s-aws-v1."
            )
            url = urlsplit(
                base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
            )
            assert url.hostname == f"sts.{region}.amazonaws.com"
            query = parse_qs(url.query)
            assert f"/{region}/sts/aws4_request" in query["X-Amz-Credential"][0]
            assert query["X-Amz-Expires"] == ["60"]
            assert "x-k8s-aws-id" in query["X-Amz-SignedHeaders"][0]
            assert kube.configuration.host == selected["endpoint"]
            assert kube.configuration.verify_ssl is True
        identity.assert_no_pending_responses()
        metadata.assert_no_pending_responses()
    assert calls == [("sts", None), ("eks", region), ("sts", region)]
    assert source.region_name == management_region
