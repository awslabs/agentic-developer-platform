"""Durable owner-bound browser FIFO claims and consumer fences."""

import base64
from decimal import Decimal
import hashlib
import json
import os
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from adp_tools.storage import serialize
from fastapi import HTTPException

from agentcore_tools.gateway_search import _json


def _packet_number(value):
    if isinstance(value, Decimal) and value.is_finite():
        return int(value) if value == value.to_integral_value() else float(value)
    raise ValueError("Invalid browser packet value")


class GatewayBrowser:
    def __init__(self, table=None, queue=None, clock=None):
        self.table = table or boto3.resource("dynamodb", region_name=os.environ["AWS_REGION"]).Table(
            os.environ["BROWSER_OPERATIONS_TABLE"])
        self.queue = queue or boto3.client("sqs", region_name=os.environ["AWS_REGION"])
        self.clock = clock or time.time

    @staticmethod
    def _partition(claims, execution_id):
        principal = claims["principal"]
        owner = [principal["tenant_id"], principal["user_id"], principal["team_id"],
                 claims.get("run_id"), claims.get("workload_id"), execution_id]
        return "GATEWAY_BROWSER#" + hashlib.sha256(_json(owner)).hexdigest()

    @staticmethod
    def _key(partition, sort_key):
        return {"event_id": partition, "arrived_at": sort_key}

    def _read(self, partition, sort_key):
        return self.table.get_item(Key=self._key(partition, sort_key), ConsistentRead=True).get("Item")

    @staticmethod
    def _digest(operation, arguments, claims):
        return hashlib.sha256(_json([operation, arguments, claims["principal"],
                                     claims.get("run_id"), claims.get("workload_id")])).hexdigest()

    @staticmethod
    def _receipt(row):
        status = {"queued": "pending", "running": "unknown"}.get(row["state"], row["state"])
        result = {"status": status, "execution_id": row["execution_id"],
                  "request_id": row["request_id"], "receipt_id": row["receipt_id"],
                  "generation": int(row["generation"])}
        if "result" in row:
            result["result"] = json.loads(json.dumps(row["result"], default=int))
        return result

    def operation_get(self, arguments, claims):
        partition = self._partition(claims, arguments["execution_id"])
        row = self._read(partition, "OP#" + arguments["request_id"])
        if not row or row["execution_id"] != arguments["execution_id"]:
            raise HTTPException(404, "Browser operation unavailable")
        return self._receipt(row)

    def artifact_read(self, arguments, claims):
        partition = self._partition(claims, arguments["execution_id"])
        artifact = self._read(partition, "ARTIFACT#" + arguments["artifact_id"])
        if not artifact:
            raise HTTPException(404, "Browser artifact unavailable")
        content = bytes(artifact["content"])
        offset = arguments.get("offset", 0)
        if offset > len(content):
            raise HTTPException(416, "Invalid artifact offset")
        chunk = content[offset:offset + 8192]
        return {"artifact_id": arguments["artifact_id"], "content_type": "application/json",
                "offset": offset, "length": len(chunk), "total_length": len(content),
                "sha256": artifact["sha256"], "data_base64": base64.b64encode(chunk).decode()}

    def submit(self, operation, arguments, claims, revalidate, assertion):
        if operation not in {"start", "step", "inspect", "close"} or revalidate() != (
                claims, arguments, "browser", operation):
            raise HTTPException(403, "Browser authority changed")
        if not isinstance(assertion, str) or not assertion:
            raise HTTPException(503, "Browser assertion unavailable")
        execution_id = arguments["execution_id"]
        partition = self._partition(claims, execution_id)
        request_id = arguments.get("request_id", "close")
        sort_key = "OP#" + request_id
        digest = self._digest(operation, arguments, claims)
        action_digest = self._digest(operation, {key: value for key, value in arguments.items()
                                                  if key != "request_id"}, claims)
        now = int(self.clock())
        try:
            row = self._read(partition, sort_key)
            if row:
                if row["digest"] != digest:
                    raise HTTPException(409, "Browser operation ID conflict")
            else:
                session = self._read(partition, "SESSION")
                if operation == "start":
                    if session:
                        raise HTTPException(409, "Browser session already claimed")
                    generation = 1
                else:
                    if (not session or session["state"] != "active" or
                            session["session_id"] != arguments["session_id"] or
                            (operation in {"step", "inspect"} and session["view_id"] != arguments["view_id"])):
                        raise HTTPException(404, "Browser session or view unavailable")
                    if session["deadline_at"] <= now:
                        raise HTTPException(403, "Browser session expired")
                    generation = session["generation"]
                row = {**self._key(partition, sort_key), "execution_id": execution_id,
                       "request_id": request_id, "receipt_id": claims["receipt_id"],
                       "operation": operation, "digest": digest, "generation": generation,
                       "state": "queued", "created": now}
                writes = [{"Put": {"TableName": self.table.name, "Item": row,
                                   "ConditionExpression": "attribute_not_exists(event_id)"}}]
                if operation in {"start", "step", "close"}:
                    writes.append({"Put": {"TableName": self.table.name,
                        "Item": {**self._key(partition, "ALIAS#" + action_digest), "request_id": request_id},
                        "ConditionExpression": "attribute_not_exists(event_id)"}})
                if operation == "start":
                    deadline = min(now + 900, claims.get("run_expires_at") or now + 900)
                    if deadline <= now:
                        raise HTTPException(403, "Browser authority expired")
                    writes.append({"Put": {"TableName": self.table.name,
                                           "Item": {**self._key(partition, "SESSION"),
                                                    "execution_id": execution_id, "start_id": request_id,
                                                    "generation": generation, "state": "starting",
                                                    "deadline_at": deadline, "cleanup_partition": "due",
                                                    "next_cleanup_at": deadline},
                                           "ConditionExpression": "attribute_not_exists(event_id)"}})
                else:
                    writes.append({"ConditionCheck": {
                        "TableName": self.table.name, "Key": self._key(partition, "SESSION"),
                        "ConditionExpression": "#state = :active AND generation = :generation AND deadline_at > :now"
                            + " AND session_id = :session"
                            + (" AND view_id = :view" if operation in {"step", "inspect"} else ""),
                        "ExpressionAttributeNames": {"#state": "state"},
                        "ExpressionAttributeValues": {":active": "active", ":generation": generation,
                                                      ":now": now, ":session": arguments["session_id"],
                                                      **({":view": arguments["view_id"]}
                                                         if operation in {"step", "inspect"} else {})},
                    }})
                transaction = []
                for entry in writes:
                    for action, details in entry.items():
                        typed = dict(details)
                        for field in ("Item", "Key", "ExpressionAttributeValues"):
                            if field in typed:
                                typed[field] = serialize(typed[field])
                        transaction.append({action: typed})
                try:
                    boto3.client("dynamodb", region_name=os.environ["AWS_REGION"]).transact_write_items(
                        TransactItems=transaction)
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                        alias = self._read(partition, "ALIAS#" + action_digest)
                        if alias and alias["request_id"] != request_id:
                            raise HTTPException(409, "Browser action already claimed") from None
                    raise
            if row["state"] == "queued":
                self.queue.send_message(
                    QueueUrl=os.environ["BROWSER_QUEUE_URL"],
                    MessageBody=json.dumps({"kind": "gateway", "operation": operation,
                        "arguments": arguments, "claims": claims, "assertion": assertion,
                        "digest": digest, "generation": int(row["generation"])}),
                    MessageGroupId=partition.removeprefix("GATEWAY_BROWSER#"),
                    MessageDeduplicationId=hashlib.sha256((partition + sort_key).encode()).hexdigest(),
                )
            return self._receipt(row)
        except (BotoCoreError, ClientError) as exc:
            raise HTTPException(503, "Browser queue unavailable") from exc


class GatewayBrowserConsumer:
    def __init__(self, browser, reauthorize, dispatch):
        self.browser = browser
        self.reauthorize = reauthorize
        self.dispatch = dispatch

    def consume(self, message):
        envelope = json.loads(message)
        if envelope.get("kind") != "gateway":
            return
        claims, arguments, operation = envelope["claims"], envelope["arguments"], envelope["operation"]
        partition = self.browser._partition(claims, arguments["execution_id"])
        request_id = arguments.get("request_id", "close")
        key = self.browser._key(partition, "OP#" + request_id)
        row = self.browser._read(partition, key["arrived_at"])
        if (not row or row["state"] != "queued" or row["operation"] != operation or
                row["digest"] != envelope["digest"] or row["generation"] != envelope["generation"] or
                row["digest"] != self.browser._digest(operation, arguments, claims)):
            return
        session = self.browser._read(partition, "SESSION")
        if (not session or session["generation"] != row["generation"] or
                session["deadline_at"] <= int(self.browser.clock()) or
                (operation != "start" and (session["state"] != "active" or
                    session["session_id"] != arguments["session_id"])) or
                (operation in {"step", "inspect"} and session["view_id"] != arguments["view_id"])):
            self.browser.table.update_item(Key=key, UpdateExpression="SET #state = :failed",
                ConditionExpression="#state = :queued",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":failed": "failed", ":queued": "queued"})
            return
        try:
            authorized = self.reauthorize(envelope) == claims
        except HTTPException as exc:
            if exc.status_code not in {401, 403, 404}:
                raise
            authorized = False
        if not authorized:
            self.browser.table.update_item(Key=key, UpdateExpression="SET #state = :failed",
                ConditionExpression="#state = :queued",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":failed": "failed", ":queued": "queued"})
            return
        try:
            self.browser.table.update_item(Key=key, UpdateExpression="SET #state = :running",
                ConditionExpression="#state = :queued AND digest = :digest AND generation = :generation",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":running": "running", ":queued": "queued",
                                           ":digest": row["digest"], ":generation": row["generation"]})
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise
        try:
            if operation == "close":
                self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                    UpdateExpression="SET #state = :closing, next_cleanup_at = :now, close_id = :request",
                    ConditionExpression="#state = :active AND generation = :generation",
                    ExpressionAttributeNames={"#state": "state"},
                    ExpressionAttributeValues={":closing": "closing", ":active": "active",
                        ":generation": row["generation"], ":now": int(self.browser.clock()),
                        ":request": request_id})
            result = self.dispatch(operation, arguments, claims)
            if result.get("status") != "confirmed":
                raise ValueError("Browser outcome uncertain")
            if operation in {"start", "step"} and (
                    not isinstance(result.get("session_id"), str) or
                    not isinstance(result.get("view_id"), str) or
                    not 0 < len(result["view_id"]) <= 256 or
                    (operation == "step" and result["session_id"] != arguments["session_id"])):
                raise ValueError("Browser state incomplete")
            if operation == "start":
                if len(result["session_id"]) != 64:
                    raise ValueError("Browser session unavailable")
                self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                    UpdateExpression="SET #state = :active, session_id = :session, view_id = :view",
                    ConditionExpression="#state = :starting AND generation = :generation",
                    ExpressionAttributeNames={"#state": "state"},
                    ExpressionAttributeValues={":active": "active", ":starting": "starting",
                        ":session": result["session_id"], ":view": result["view_id"],
                        ":generation": row["generation"]})
            elif operation == "step":
                self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                    UpdateExpression="SET view_id = :new, generation = :next",
                    ConditionExpression="#state = :active AND generation = :generation AND view_id = :previous",
                    ExpressionAttributeNames={"#state": "state"},
                    ExpressionAttributeValues={":active": "active", ":generation": row["generation"],
                        ":previous": arguments["view_id"], ":new": result["view_id"],
                        ":next": row["generation"] + 1})
            elif operation == "close":
                if (result.get("termination_confirmed") is not True or
                        result.get("session_id") != arguments["session_id"]):
                    raise ValueError("Browser termination unconfirmed")
                self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                    UpdateExpression="SET #state = :closed REMOVE cleanup_partition, next_cleanup_at",
                    ConditionExpression="#state = :closing AND generation = :generation",
                    ExpressionAttributeNames={"#state": "state"},
                    ExpressionAttributeValues={":closed": "closed", ":closing": "closing",
                                               ":generation": row["generation"]})
            self.browser.table.update_item(Key=key, UpdateExpression="SET #state = :confirmed, #result = :result",
                ConditionExpression="#state = :running AND digest = :digest",
                ExpressionAttributeNames={"#state": "state", "#result": "result"},
                ExpressionAttributeValues={":confirmed": "confirmed", ":running": "running",
                                           ":digest": row["digest"], ":result": result})
        except Exception:
            self.browser.table.update_item(Key=key, UpdateExpression="SET #state = :unknown",
                ConditionExpression="#state = :running",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":unknown": "unknown", ":running": "running"})


class GatewayBrowserProvider:
    def __init__(self, browser, request=None):
        self.browser = browser
        if request is None:
            from agentcore_tools.browser_runtime.local_browser import investigation_request
            request = investigation_request
        self.request = request

    def __call__(self, operation, arguments, claims):
        partition = self.browser._partition(claims, arguments["execution_id"])
        session = self.browser._read(partition, "SESSION")
        if not session:
            raise HTTPException(404, "Browser session unavailable")
        if operation == "start":
            packet = self.request("start", {"url": arguments["url"]})
            token = packet.pop("session_token")
            provider_id = packet.get("manifest", {}).get("session_id", "")
            if not isinstance(token, str) or not token or not isinstance(provider_id, str) or not provider_id:
                raise ValueError("Browser provider identity unavailable")
            self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                UpdateExpression="SET provider_token = :token, provider_id = :provider",
                ConditionExpression="#state = :starting AND generation = :generation",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":starting": "starting", ":generation": session["generation"],
                                           ":token": token, ":provider": provider_id})
            handle = hashlib.sha256(_json([partition, session["start_id"]])).hexdigest()
        else:
            if session.get("session_id") != arguments["session_id"] or not session.get("provider_token"):
                raise HTTPException(404, "Browser session unavailable")
            handle = session["session_id"]
            if operation == "inspect":
                packet = session.get("packet")
                if not packet:
                    raise HTTPException(404, "Browser evidence unavailable")
                packet = json.loads(packet if isinstance(packet, str) else json.dumps(packet, default=_packet_number))
            else:
                payload = {"session_token": session["provider_token"]}
                if operation == "step":
                    payload.update({field: value for field, value in arguments.items()
                                    if field not in {"execution_id", "request_id", "session_id"}})
                packet = self.request("close" if operation == "close" else "step", payload)
        if operation == "close":
            if packet.get("cleanup_status") != "stopped" or packet.get("session_open") is not False:
                raise ValueError("Browser stop unconfirmed")
            return {"status": "confirmed", "session_id": handle, "termination_confirmed": True,
                    "cleanup_status": "stopped"}
        if packet.get("view_id") is None:
            raise ValueError("Browser view unavailable")
        content = _json(packet)
        if len(content) > 128000:
            raise ValueError("Browser evidence exceeds bound")
        artifact_id = arguments["request_id"]
        digest = hashlib.sha256(content).hexdigest()
        self.browser.table.put_item(Item={**self.browser._key(partition, "ARTIFACT#" + artifact_id),
            "content": content, "sha256": digest, "byte_length": len(content)},
            ConditionExpression="attribute_not_exists(event_id)")
        if operation in {"start", "step"}:
            self.browser.table.update_item(Key=self.browser._key(partition, "SESSION"),
                UpdateExpression="SET packet = :packet",
                ConditionExpression="generation = :generation",
                ExpressionAttributeValues={":packet": content.decode(), ":generation": session["generation"]})
        return {"status": "confirmed", "session_id": handle, "view_id": packet["view_id"],
                "artifact": {"artifact_id": artifact_id, "content_sha256": digest,
                             "byte_length": len(content), "content_type": "application/json"}}


class GatewayBrowserReconciler:
    def __init__(self, browser, request):
        self.browser = browser
        self.request = request

    def run_once(self):
        now = int(self.browser.clock())
        page = self.browser.table.query(IndexName="cleanup-due",
            KeyConditionExpression="cleanup_partition = :due AND next_cleanup_at <= :now",
            ExpressionAttributeValues={":due": "due", ":now": now}, Limit=25)
        for candidate in page["Items"]:
            key = self.browser._key(candidate["event_id"], "SESSION")
            try:
                self.browser.table.update_item(Key=key,
                    UpdateExpression="SET #state = :closing, next_cleanup_at = :retry",
                    ConditionExpression="cleanup_partition = :due AND next_cleanup_at <= :now AND #state <> :closed",
                    ExpressionAttributeNames={"#state": "state"},
                    ExpressionAttributeValues={":due": "due", ":now": now, ":closing": "closing",
                                               ":closed": "closed", ":retry": now + 60})
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    continue
                raise
            session = self.browser._read(candidate["event_id"], "SESSION")
            if not session.get("provider_token"):
                continue
            try:
                packet = self.request("close", {"session_token": session["provider_token"]})
            except (RuntimeError, ValueError, ClientError, BotoCoreError):
                continue
            if not isinstance(packet, dict) or packet.get("cleanup_status") != "stopped" or packet.get("session_open") is not False:
                continue
            if session.get("close_id"):
                operation = self.browser._key(candidate["event_id"], "OP#" + session["close_id"])
                result = {"status": "confirmed", "session_id": session["session_id"],
                          "termination_confirmed": True, "cleanup_status": "stopped"}
                try:
                    self.browser.table.update_item(Key=operation,
                        UpdateExpression="SET #state = :confirmed, #result = :result",
                        ConditionExpression="#state = :unknown OR #state = :running",
                        ExpressionAttributeNames={"#state": "state", "#result": "result"},
                        ExpressionAttributeValues={":confirmed": "confirmed", ":unknown": "unknown",
                                                   ":running": "running", ":result": result})
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                        raise
            self.browser.table.update_item(Key=key,
                UpdateExpression="SET #state = :closed, cleanup_status = :confirmed REMOVE cleanup_partition, next_cleanup_at",
                ConditionExpression="#state = :closing AND provider_token = :token",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":closed": "closed", ":closing": "closing", ":confirmed": "confirmed",
                                           ":token": session["provider_token"]})
