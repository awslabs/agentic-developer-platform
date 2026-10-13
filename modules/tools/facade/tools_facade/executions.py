"""Durable, owner-bound tool executions in the separately provisioned tools namespace."""

import base64
import hashlib
import json
import os
import time
from uuid import UUID, uuid4

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from tools_facade.encoding import canonical

ADMISSION_KEY = "CONTROL#admission-off"


class ExecutionStore:
    def __init__(self, client=None, table=None, clock=None):
        self.client = client
        self.table = table
        self.clock = clock or time.time

    def _table(self):
        name = self.table or os.environ.get("ADP_TOOLS_EXECUTION_TABLE")
        if not name:
            raise HTTPException(503, "tool execution store unavailable")
        return name

    def _client(self):
        return self.client or boto3.client("dynamodb", region_name=os.environ["AWS_REGION"])

    def _admission_guard(self):
        return {"ConditionCheck": {
            "TableName": self._table(), "Key": {"execution_id": {"S": ADMISSION_KEY}},
            "ConditionExpression": "attribute_not_exists(execution_id)",
        }}

    def _admission_open(self):
        return not self._client().get_item(TableName=self._table(),
            Key={"execution_id": {"S": ADMISSION_KEY}}, ConsistentRead=True).get("Item")

    @staticmethod
    def _permits(item, tool):
        try:
            original = item["tool"]["S"]
            grants = json.loads(item["frozen_grants"]["S"])
            return (isinstance(grants, list) and tool in grants and
                    (tool == original or original == "code_interpreter___start" and
                     tool.startswith("code_interpreter___") or original == "browser___start" and
                     tool.startswith("browser___")))
        except (KeyError, ValueError, TypeError):
            return False

    def admit(self, execution_id: UUID | None, tool: str, decision) -> str:
        now = int(self.clock())
        owner = decision.principal
        binding = (f"run:{decision.run_id}:{decision.workload_id}" if decision.run_id else "human")
        if decision.run_id and (not decision.workload_id or not decision.run_expires_at):
            raise HTTPException(503, "tool authority unavailable")
        if execution_id is None:
            deadline = min(now + 900, decision.run_expires_at or now + 900)
            if deadline <= now:
                raise HTTPException(403, "tool authority refused")
            identifier = str(uuid4())
            item = self._execution_item(identifier, tool, owner, binding, deadline)
            try:
                self._client().transact_write_items(TransactItems=[
                    self._admission_guard(), {"Put": {
                        "TableName": self._table(), "Item": item,
                        "ConditionExpression": "attribute_not_exists(execution_id)",
                    }},
                ])
            except (ClientError, BotoCoreError):
                try:
                    if not self._admission_open():
                        raise HTTPException(403, "tool admission disabled") from None
                except (ClientError, BotoCoreError):
                    pass
                raise HTTPException(503, "tool execution store unavailable") from None
            return identifier

        identifier = str(execution_id)
        try:
            reply = self._client().get_item(TableName=self._table(), Key={"execution_id": {"S": identifier}},
                                            ConsistentRead=True)
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "tool execution store unavailable") from None

        item = reply.get("Item", {})
        if any(item.get(field, {}).get("S") != value for field, value in (
            ("schema_version", "1.0"), ("tenant_id", owner.tenant_id), ("owner_id", owner.user_id),
            ("team_id", owner.team_id), ("binding", binding),
        )) or not self._permits(item, tool):
            raise HTTPException(404, "not found")
        if (item.get("state", {}).get("S") != "active" or
                int(item.get("deadline_at", {}).get("N", "0")) <= now or
                decision.run_expires_at is not None and decision.run_expires_at <= now):
            raise HTTPException(403, "tool execution closed")
        return identifier

    @staticmethod
    def _execution_item(identifier, tool, owner, binding, deadline, frozen_grants=None):
        return {
            "execution_id": {"S": identifier}, "schema_version": {"S": "1.0"},
            "tenant_id": {"S": owner.tenant_id}, "owner_id": {"S": owner.user_id},
            "team_id": {"S": owner.team_id}, "binding": {"S": binding},
            "tool": {"S": tool}, "frozen_grants": {"S": json.dumps(frozen_grants or [tool])},
            "deadline_at": {"N": str(deadline)}, "retention_ttl": {"N": str(deadline + 30 * 86400)},
            "generation": {"N": "1"}, "state": {"S": "active"},
            "cleanup_partition": {"S": "due"}, "next_cleanup_at": {"N": str(deadline)},
        }

    def claim(self, execution_id: UUID | None, request_id: UUID, tool: str, arguments: dict, decision,
              frozen_grants=None):
        now = int(self.clock())
        owner = decision.principal
        operation_key = f"OP#{owner.tenant_id}#{owner.user_id}#{tool}#{request_id}"
        digest = hashlib.sha256(canonical(arguments)).hexdigest()
        identifier = str(execution_id or uuid4())
        if execution_id is not None:
            self.admit(execution_id, tool, decision)
        else:
            if decision.run_id and (not decision.workload_id or not decision.run_expires_at):
                raise HTTPException(503, "tool authority unavailable")
            deadline = min(now + 900, decision.run_expires_at or now + 900)
            if deadline <= now:
                raise HTTPException(403, "tool authority refused")
        operation = {
            "execution_id": {"S": operation_key}, "schema_version": {"S": "1.0"},
            "owner_id": {"S": owner.user_id}, "tenant_id": {"S": owner.tenant_id},
            "team_id": {"S": owner.team_id}, "binding": {"S":
                f"run:{decision.run_id}:{decision.workload_id}" if decision.run_id else "human"},
            "tool": {"S": tool}, "request_id": {"S": str(request_id)},
            "request_digest": {"S": digest}, "operation_execution_id": {"S": identifier},
            "receipt_id": {"S": decision.receipt_id}, "status": {"S": "pending"},
            "dispatch_intent": {"S": "claimed"}, "retention_ttl": {"N": str(now + 31 * 86400)},
        }
        transaction = [self._admission_guard()]
        if execution_id is None:
            transaction.append({"Put": {"TableName": self._table(),
                                        "Item": self._execution_item(identifier, tool, owner,
                                            operation["binding"]["S"], deadline, frozen_grants),
                                        "ConditionExpression": "attribute_not_exists(execution_id)"}})
        else:
            transaction.append({"ConditionCheck": {
                "TableName": self._table(), "Key": {"execution_id": {"S": identifier}},
                "ConditionExpression": "#state = :active AND deadline_at > :now",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {":active": {"S": "active"}, ":now": {"N": str(now)}},
            }})
        transaction.append({"Put": {"TableName": self._table(), "Item": operation,
                                    "ConditionExpression": "attribute_not_exists(execution_id)"}})
        for attempt in range(5):
            try:
                self._client().transact_write_items(TransactItems=transaction)
                return operation_key, operation, True
            except (ClientError, BotoCoreError):
                try:
                    existing = self._client().get_item(TableName=self._table(),
                        Key={"execution_id": {"S": operation_key}}, ConsistentRead=True).get("Item")
                    admission_open = self._admission_open() if not existing else True
                except (ClientError, BotoCoreError):
                    raise HTTPException(503, "tool execution store unavailable") from None
                if existing:
                    self.admit(UUID(existing["operation_execution_id"]["S"]), tool, decision)
                    if execution_id is not None and existing["operation_execution_id"]["S"] != identifier:
                        raise HTTPException(404, "not found")
                    if existing.get("request_digest", {}).get("S") != digest:
                        raise HTTPException(409, "request id payload conflict")
                    return operation_key, existing, False
                if not admission_open:
                    raise HTTPException(403, "tool admission disabled") from None
                if attempt < 4:
                    time.sleep(0.01 * (attempt + 1))
        raise HTTPException(503, "tool execution store unavailable")

    def dispatched(self, operation_key: str):
        try:
            client = self._client()
            operation = client.get_item(TableName=self._table(), Key={"execution_id": {"S": operation_key}},
                                        ConsistentRead=True).get("Item", {})
            identifier = operation["operation_execution_id"]["S"]
            client.transact_write_items(TransactItems=[
                self._admission_guard(),
                {"ConditionCheck": {
                    "TableName": self._table(), "Key": {"execution_id": {"S": identifier}},
                    "ConditionExpression": "#state = :active AND deadline_at > :now",
                    "ExpressionAttributeNames": {"#state": "state"},
                    "ExpressionAttributeValues": {":active": {"S": "active"},
                                                  ":now": {"N": str(int(self.clock()))}},
                }},
                {"Update": {
                    "TableName": self._table(), "Key": {"execution_id": {"S": operation_key}},
                    "UpdateExpression": "SET #status = :unknown, dispatch_intent = :dispatched",
                    "ConditionExpression": "#status = :pending AND dispatch_intent = :claimed",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {":unknown": {"S": "unknown"}, ":pending": {"S": "pending"},
                                                   ":dispatched": {"S": "dispatched"},
                                                   ":claimed": {"S": "claimed"}},
                }},
            ])
        except KeyError:
            raise HTTPException(503, "tool execution store unavailable") from None
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                try:
                    execution = client.get_item(
                        TableName=self._table(), Key={"execution_id": {"S": identifier}},
                        ConsistentRead=True,
                    ).get("Item", {})
                except (ClientError, BotoCoreError):
                    raise HTTPException(503, "tool execution store unavailable") from None
                if execution.get("state", {}).get("S") != "active" or int(
                    execution.get("deadline_at", {}).get("N", "0")
                ) <= int(self.clock()):
                    raise HTTPException(403, "tool execution closed") from None
                try:
                    if not self._admission_open():
                        raise HTTPException(403, "tool admission disabled") from None
                except (ClientError, BotoCoreError):
                    raise HTTPException(503, "tool execution store unavailable") from None
            raise HTTPException(503, "tool execution store unavailable") from None
        except BotoCoreError:
            raise HTTPException(503, "tool execution store unavailable") from None

    def close(self, execution_id: UUID, tool: str, decision):
        owner = decision.principal
        binding = f"run:{decision.run_id}:{decision.workload_id}" if decision.run_id else "human"
        if (decision.run_id and (not decision.workload_id or not decision.run_expires_at)
                or decision.run_expires_at is not None and decision.run_expires_at <= int(self.clock())):
            raise HTTPException(403, "tool authority refused")
        key = {"execution_id": {"S": str(execution_id)}}

        def read_owned():
            item = self._client().get_item(TableName=self._table(), Key=key, ConsistentRead=True).get("Item", {})
            if any(item.get(field, {}).get("S") != value for field, value in (
                ("schema_version", "1.0"), ("tenant_id", owner.tenant_id),
                ("owner_id", owner.user_id), ("team_id", owner.team_id),
                ("binding", binding), ("tool", tool),
            )) or not self._permits(item, tool):
                raise HTTPException(404, "not found")
            return item

        try:
            item = read_owned()
            if item.get("state", {}).get("S") == "active":
                now = int(self.clock())
                try:
                    item = self._client().update_item(
                        TableName=self._table(), Key=key,
                        UpdateExpression="SET #state = :closing, cleanup_status = :unknown, next_cleanup_at = :now",
                        ConditionExpression=("#state = :active AND schema_version = :version "
                            "AND tenant_id = :tenant AND owner_id = :owner AND team_id = :team "
                            "AND binding = :binding AND tool = :tool AND frozen_grants = :grants"),
                        ExpressionAttributeNames={"#state": "state"},
                        ExpressionAttributeValues={
                            ":active": {"S": "active"}, ":closing": {"S": "closing"},
                            ":unknown": {"S": "unknown"}, ":now": {"N": str(now)},
                            ":version": {"S": "1.0"}, ":tenant": {"S": owner.tenant_id},
                            ":owner": {"S": owner.user_id}, ":team": {"S": owner.team_id},
                            ":binding": {"S": binding}, ":tool": {"S": tool},
                            ":grants": item["frozen_grants"],
                        }, ReturnValues="ALL_NEW",
                    )["Attributes"]
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                        raise
                    item = read_owned()
                    if item.get("state", {}).get("S") == "active":
                        raise HTTPException(503, "tool execution store unavailable") from None
            return {
                "execution_id": str(execution_id), "state": item["state"]["S"],
                "cleanup_status": item.get("cleanup_status", {}).get("S", "unknown"),
            }
        except (ClientError, BotoCoreError, KeyError):
            raise HTTPException(503, "tool execution store unavailable") from None

    def confirm_closed(self, execution_id: UUID, tool: str, decision):
        current = self.close(execution_id, tool, decision)
        if current["cleanup_status"] == "confirmed":
            return current
        owner = decision.principal
        binding = f"run:{decision.run_id}:{decision.workload_id}" if decision.run_id else "human"
        try:
            row = self._client().update_item(
                TableName=self._table(), Key={"execution_id": {"S": str(execution_id)}},
                UpdateExpression="SET #state = :closed, cleanup_status = :confirmed",
                ConditionExpression=("#state = :closing AND schema_version = :version AND tenant_id = :tenant "
                                     "AND owner_id = :owner AND team_id = :team AND binding = :binding "
                                     "AND tool = :tool"),
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":closing": {"S": "closing"}, ":closed": {"S": "closed"},
                    ":confirmed": {"S": "confirmed"}, ":version": {"S": "1.0"},
                    ":tenant": {"S": owner.tenant_id}, ":owner": {"S": owner.user_id},
                    ":team": {"S": owner.team_id}, ":binding": {"S": binding}, ":tool": {"S": tool}},
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except (ClientError, BotoCoreError):
            return self.close(execution_id, tool, decision)
        return {"execution_id": str(execution_id), "state": row["state"]["S"],
                "cleanup_status": row["cleanup_status"]["S"]}

    def fence_due(self):
        now = int(self.clock())
        key = None
        while True:
            options = {
                "TableName": self._table(), "IndexName": "cleanup-due",
                "KeyConditionExpression": "cleanup_partition = :due AND next_cleanup_at <= :now",
                "ExpressionAttributeValues": {":due": {"S": "due"}, ":now": {"N": str(now)}},
                "Limit": 50,
            }
            if key:
                options["ExclusiveStartKey"] = key
            try:
                page = self._client().query(**options)
            except (ClientError, BotoCoreError):
                raise HTTPException(503, "tool execution store unavailable") from None
            for item in page["Items"]:
                if item.get("state", {}).get("S") != "active" or int(item["deadline_at"]["N"]) > now:
                    continue
                try:
                    self._client().update_item(
                        TableName=self._table(), Key={"execution_id": item["execution_id"]},
                        UpdateExpression="SET #state = :closing, cleanup_status = :unknown, next_cleanup_at = :retry",
                        ConditionExpression="#state = :active AND deadline_at <= :now",
                        ExpressionAttributeNames={"#state": "state"},
                        ExpressionAttributeValues={
                            ":closing": {"S": "closing"}, ":unknown": {"S": "unknown"},
                            ":active": {"S": "active"}, ":now": {"N": str(now)},
                            ":retry": {"N": str(now + 60)},
                        },
                    )
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                        raise HTTPException(503, "tool execution store unavailable") from None
                except BotoCoreError:
                    raise HTTPException(503, "tool execution store unavailable") from None
            key = page.get("LastEvaluatedKey")
            if not key:
                return

    def confirmed(self, operation_key: str, result):
        tool_result = result.get("result")
        failed = "error" in result or (isinstance(tool_result, dict) and tool_result.get("isError") is True)
        outcome = "error" if failed else "success"
        try:
            reply = self._client().update_item(TableName=self._table(), Key={"execution_id": {"S": operation_key}},
                UpdateExpression="SET #status = :confirmed, result_status = :outcome, result_json = :result",
                ConditionExpression="#status = :unknown AND dispatch_intent = :dispatched",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":confirmed": {"S": "confirmed"}, ":unknown": {"S": "unknown"},
                                           ":dispatched": {"S": "dispatched"}, ":outcome": {"S": outcome},
                                           ":result": {"S": json.dumps(result)}}, ReturnValues="ALL_NEW")
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "tool execution store unavailable") from None
        return reply["Attributes"]

    def lookup(self, execution_id: UUID, request_id: UUID, tool: str, decision):
        owner = decision.principal
        binding = f"run:{decision.run_id}:{decision.workload_id}" if decision.run_id else "human"
        if (decision.run_id and (not decision.workload_id or not decision.run_expires_at)
                or decision.run_expires_at is not None and decision.run_expires_at <= int(self.clock())):
            raise HTTPException(403, "tool authority refused")
        operation_key = f"OP#{owner.tenant_id}#{owner.user_id}#{tool}#{request_id}"
        try:
            client = self._client()
            operation = client.get_item(TableName=self._table(), Key={"execution_id": {"S": operation_key}},
                                        ConsistentRead=True).get("Item", {})
            execution = client.get_item(TableName=self._table(), Key={"execution_id": {"S": str(execution_id)}},
                                        ConsistentRead=True).get("Item", {})
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "tool execution store unavailable") from None
        if (any(operation.get(field, {}).get("S") != value for field, value in (
                ("schema_version", "1.0"), ("tenant_id", owner.tenant_id), ("owner_id", owner.user_id),
                ("team_id", owner.team_id), ("binding", binding), ("tool", tool),
                ("request_id", str(request_id)), ("operation_execution_id", str(execution_id)),
            )) or any(execution.get(field, {}).get("S") != value for field, value in (
                ("schema_version", "1.0"), ("tenant_id", owner.tenant_id), ("owner_id", owner.user_id),
                ("team_id", owner.team_id), ("binding", binding),
            )) or not self._permits(execution, tool)):
            raise HTTPException(404, "not found")
        return operation

    @staticmethod
    def result_chunk(operation, offset: int, length: int):
        if operation.get("status", {}).get("S") != "confirmed" or "result_json" not in operation:
            raise HTTPException(404, "not found")
        data = operation["result_json"]["S"].encode("utf-8")
        if offset > len(data) or length < 1 or length > 8192:
            raise HTTPException(416, "invalid artifact range")
        chunk = data[offset:offset + length]
        return {
            "artifact_id": "result", "content_type": "application/json", "offset": offset,
            "length": len(chunk), "total_length": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "data_base64": base64.b64encode(chunk).decode("ascii"),
        }

    @staticmethod
    def receipt(operation):
        response = {
            "execution_id": operation["operation_execution_id"]["S"],
            "request_id": operation["request_id"]["S"],
            "receipt_id": operation["receipt_id"]["S"],
            "root_human_id": operation["owner_id"]["S"],
            "status": operation["status"]["S"],
        }
        if response["status"] == "confirmed":
            response["result_status"] = operation["result_status"]["S"]
            response["result"] = json.loads(operation["result_json"]["S"])
        return response
