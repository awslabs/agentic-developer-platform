from unittest.mock import Mock

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from fastapi import HTTPException

from src.internal.tools_policy import ToolsPolicyStore

TENANT = "tenant-one"
OWNER = "00000000-0000-4000-8000-000000000001"


def item(**updates):
    record = {
        "record_type": "TOOLS_POLICY",
        "schema_version": "1.0",
        "tenant_id": TENANT,
        "owner_id": OWNER,
        "status": "active",
        "allowed_tools": ["websearch.search"],
    }
    record.update(updates)
    return {key: TypeSerializer().serialize(value) for key, value in record.items()}


def test_tools_policy_uses_separate_owned_namespace_and_consistent_read():
    client = Mock()
    client.get_item.return_value = {"Item": item()}
    result = ToolsPolicyStore(table_name="authority", client=client).get(tenant_id=TENANT, owner_id=OWNER)
    assert result["allowed_tools"] == ["websearch.search"]
    client.get_item.assert_called_once_with(
        TableName="authority",
        ConsistentRead=True,
        Key={"pk": {"S": "TENANT#tenant-one"}, "sk": {"S": f"TOOLS_POLICY#{OWNER}"}},
    )


@pytest.mark.parametrize(
    "corruption", [{"tenant_id": "another-tenant"}, {"owner_id": "other"}, {"record_type": "TASK_SERVICE_POLICY"}, {"schema_version": "2.0"}]
)
def test_wrong_owner_or_schema_never_grants_tools(corruption):
    client = Mock()
    client.get_item.return_value = {"Item": item(**corruption)}
    with pytest.raises(HTTPException) as refused:
        ToolsPolicyStore(table_name="authority", client=client).get(tenant_id=TENANT, owner_id=OWNER)
    assert refused.value.status_code == 503


def test_missing_policy_does_not_grant_tools():
    client = Mock()
    client.get_item.return_value = {}
    assert ToolsPolicyStore(table_name="authority", client=client).get(tenant_id=TENANT, owner_id=OWNER) is None


def test_consent_update_is_conditional_on_owner_and_entitlements():
    client = Mock()
    ToolsPolicyStore(table_name="authority", client=client).put_consent(
        tenant_id=TENANT, owner_id=OWNER, allowed_tools=["websearch.search"], consented_tools=[]
    )
    params = client.update_item.call_args.kwargs
    assert params["Key"] == {"pk": {"S": f"TENANT#{TENANT}"}, "sk": {"S": f"TOOLS_POLICY#{OWNER}"}}
    assert params["ExpressionAttributeValues"][":consent"] == {"L": []}
    assert params["ExpressionAttributeValues"][":allowed"] == {"L": [{"S": "websearch.search"}]}
    assert "owner_id = :owner" in params["ConditionExpression"]


def test_stale_entitlements_refuse_consent_write():
    client = Mock()
    client.update_item.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    with pytest.raises(HTTPException) as refused:
        ToolsPolicyStore(table_name="authority", client=client).put_consent(
            tenant_id=TENANT, owner_id=OWNER, allowed_tools=["websearch.search"], consented_tools=[]
        )
    assert refused.value.status_code == 409
