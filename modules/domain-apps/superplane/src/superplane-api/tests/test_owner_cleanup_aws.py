"""Owner observation uses current consent and the registered Product AWS role."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from harness_jobs.identity import OperationRefused

from app.adapters import owner_cleanup_aws as adapter


@pytest.fixture
def binding():
    return dict(
        credential_reference_id="connection-id",
        product_id="product-id",
        project_id="project-id",
        aws_account_id="123456789012",
        role_arn="arn:aws:iam::123456789012:role/example",
        region="eu-west-1",
    )


def row(binding):
    return dict(
        id=binding["credential_reference_id"],
        service="aws",
        credential_type="aws_role",
        scope="product",
        product_id=binding["product_id"],
        agent_consent=True,
        scopes=dict(account_id=binding["aws_account_id"], role_arn=binding["role_arn"]),
        expires_at="2099-01-01T00:00:00Z",
    )


def test_metadata_requires_exact_current_connection(binding):
    adapter.validate_metadata([row(binding)], binding)
    cases = [
        {"id": "other"},
        {"service": "nebius"},
        {"scope": "user"},
        {"product_id": "other"},
        {"agent_consent": False},
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"scopes": {"account_id": "999999999999", "role_arn": binding["role_arn"]}},
        {"scopes": {"account_id": binding["aws_account_id"], "role_arn": "other"}},
    ]
    for changes in cases:
        value = deepcopy(row(binding))
        value.update(changes)
        with pytest.raises(OperationRefused):
            adapter.validate_metadata([value], binding)
    with pytest.raises(OperationRefused):
        adapter.validate_metadata([row(binding), row(binding)], binding)


@pytest.mark.parametrize("problem", [None, "account", "role", "expired", "project"])
async def test_session_proves_real_role_identity(binding, monkeypatch, problem):
    credentials = dict(
        access_key_id="temporary",
        secret_access_key="private-test-secret",
        session_token="temporary-session",
        expiration="2099-01-01T00:00:00Z",
    )
    if problem == "expired":
        credentials["expiration"] = "2000-01-01T00:00:00Z"
    broker = AsyncMock(
        return_value=(
            "other" if problem == "project" else binding["project_id"],
            row(binding),
            credentials,
        )
    )
    monkeypatch.setattr(adapter, "product_session", broker)
    identity = dict(
        Account=binding["aws_account_id"],
        Arn="arn:aws:sts::123456789012:assumed-role/example/session",
    )
    if problem == "account":
        identity["Account"] = "999999999999"
    if problem == "role":
        identity["Arn"] = "arn:aws:sts::123456789012:assumed-role/other/session"
    sts = Mock()
    sts.get_caller_identity.return_value = identity
    session = Mock()
    session.client.return_value = sts
    constructor = Mock(return_value=session)
    monkeypatch.setattr(adapter.boto3, "Session", constructor)
    request = SimpleNamespace(headers={"authorization": "Bearer owner-token"})
    if problem:
        with pytest.raises(OperationRefused):
            await adapter.session(request, binding)
    else:
        result = await adapter.session(request, binding)
        assert result is session
        assert result._superplane_role_arn == binding["role_arn"]
        sts.get_caller_identity.assert_called_once_with()
    if problem in {"expired", "project"}:
        constructor.assert_not_called()
    assert broker.call_args.args[0] == "Bearer owner-token"
