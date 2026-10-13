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

    def put_consent(self, *, tenant_id, owner_id, allowed_tools, consented_tools):
        try:
            self.client.update_item(
                TableName=self.table_name,
                Key={"pk": {"S": f"TENANT#{tenant_id}"}, "sk": {"S": f"TOOLS_POLICY#{owner_id}"}},
                UpdateExpression="SET consented_tools = :consent",
                ConditionExpression=(
                    "record_type = :record AND schema_version = :version AND "
                    "tenant_id = :tenant AND owner_id = :owner AND #status = :active AND allowed_tools = :allowed"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":record": {"S": "TOOLS_POLICY"},
                    ":version": {"S": "1.0"},
                    ":tenant": {"S": tenant_id},
                    ":owner": {"S": owner_id},
                    ":active": {"S": "active"},
                    ":allowed": {"L": [{"S": tool} for tool in allowed_tools]},
                    ":consent": {"L": [{"S": tool} for tool in consented_tools]},
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise HTTPException(409, "tool policy changed; reload and retry") from None
            raise HTTPException(503, "tool policy unavailable") from None
        except BotoCoreError:
            raise HTTPException(503, "tool policy unavailable") from None
