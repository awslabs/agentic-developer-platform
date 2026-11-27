"""Real SDK auth selection must attach EKS credentials before the first request."""

import base64
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock
from uuid import uuid4

import boto3
import pytest
from superplane_bootstrap.errors import BootstrapRefused

from workspace_provisioning.credential_controller import transports
from workspace_provisioning.credential_controller.registry import Authority

from .test_credential_authority import authority_document


@pytest.mark.parametrize("management", [False, True], ids=["issuer", "projector"])
@pytest.mark.parametrize("changed", ["role", "entry"])
def test_sdk_auth_settings_seed_first_request_and_recheck_authority(
    monkeypatch, tmp_path, management, changed
):
    doc = authority_document()
    authority = Authority.read(str(uuid4()), json.dumps(doc))
    workspace = str(uuid4())
    actor = doc["projector" if management else "issuer"]
    target = authority.target(workspace, management=management)
    source = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        aws_session_token="testing",
        region_name=target.region,
    )
    sts = source.client("sts", region_name=target.region)
    sts.get_caller_identity = Mock(return_value={"UserId": actor["role_id"] + ":test"})
    role = {"Arn": actor["role_arn"], "RoleId": actor["role_id"]}
    entry = {
        "accessEntryArn": actor["access_entry_arn"],
        "principalArn": actor["role_arn"],
        "username": actor["username"],
        "kubernetesGroups": [actor["group"]],
        "type": "STANDARD",
    }
    iam = SimpleNamespace(
        get_role=Mock(side_effect=lambda **_: {"Role": deepcopy(role)})
    )
    eks = SimpleNamespace(
        describe_access_entry=Mock(
            side_effect=lambda **_: {"accessEntry": deepcopy(entry)}
        ),
        describe_cluster=Mock(
            return_value={
                "cluster": {
                    "arn": target.cluster_arn,
                    "endpoint": target.endpoint,
                    "certificateAuthority": {"data": target.certificate_authority_data},
                    "status": "ACTIVE",
                }
            }
        ),
    )
    monkeypatch.setattr(
        source,
        "client",
        lambda service, **_: {"iam": iam, "sts": sts, "eks": eks}[service],
    )
    monkeypatch.setattr(transports, "assume_session", lambda *_, **__: source)
    verify = Mock()
    grants = transports._transport(
        authority, source, verify, tmp_path, workspace, management=management
    )
    api = grants.client.client
    try:
        # Exercise the SDK's real request-auth path, never call the hook directly.
        settings = api.configuration.auth_settings()
        assert settings["BearerToken"]["key"] == "authorization"
        before = iam.get_role.call_count
        headers = {}
        api.update_params_for_auth(headers, [], ["BearerToken"])
        assert iam.get_role.call_count == before + 1
        token = headers["authorization"].removeprefix("Bearer k8s-aws-v1.")
        url = urlsplit(
            base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        )
        assert url.hostname == f"sts.{target.region}.amazonaws.com"
        query = parse_qs(url.query)
        assert "x-k8s-aws-id" in query["X-Amz-SignedHeaders"][0]
        assert query["X-Amz-Expires"] == ["60"]
        assert api.configuration.host == target.endpoint
        assert api.configuration.verify_ssl is True
        if changed == "role":
            role["RoleId"] = "replaced-role"
        else:
            entry["kubernetesGroups"] = ["replaced-group"]
        with pytest.raises(BootstrapRefused, match="replaced|entry changed"):
            api.update_params_for_auth({}, [], ["BearerToken"])
    finally:
        api.close()
