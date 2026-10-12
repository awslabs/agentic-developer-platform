"""Read explicit tools grants from the existing protected authority table."""

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException


class ToolsPolicyStore:
    def __init__(self, *, table_name, client):
        self.table_name = table_name
        self.client = client

    def get(self, *, tenant_id, owner_id):
        try:
            item = self.client.get_item(
                TableName=self.table_name,
                Key={"pk": {"S": f"TENANT#{tenant_id}"}, "sk": {"S": f"TOOLS_POLICY#{owner_id}"}},
                ConsistentRead=True,
            ).get("Item")
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "tool policy unavailable") from None
        if item is None:
            return None
        try:
            policy = {key: TypeDeserializer().deserialize(value) for key, value in item.items()}
            if (
                policy.get("record_type") != "TOOLS_POLICY"
                or policy.get("schema_version") != "1.0"
                or policy.get("tenant_id") != tenant_id
                or policy.get("owner_id") != owner_id
            ):
                raise ValueError("Tools policy owner mismatch")
        except (TypeError, ValueError, KeyError):
            raise HTTPException(503, "tool policy unavailable") from None
        return policy
