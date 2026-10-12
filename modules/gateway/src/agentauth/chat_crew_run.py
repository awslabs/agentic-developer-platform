"""Lease-scoped run rows for persistent chat model attribution."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from src.crew.targets import TargetKind


class CrewRunConflictError(Exception):
    pass


class CrewRunStore:
    def __init__(self, table):
        self.table = table

    def mint(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        lease_generation: int,
        lease_expires_at: int,
        target_kind: TargetKind,
        target_ref: str,
        now: int,
        creation_update: dict | None = None,
    ) -> str:
        if not all((tenant_id, user_id, session_id, target_ref)) or target_kind not in ("eks-pod", "ec2-instance"):
            raise ValueError("crew run owner and target required")
        if lease_generation < 1 or lease_expires_at <= now:
            raise ValueError("crew run requires a live lease")
        run_id = str(uuid4())
        arrived_at = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        marker = {
            "event_id": f"crew-lease#{tenant_id}#{session_id}#{lease_generation}",
            "arrived_at": "crew",
            "run_id": run_id,
            "run_arrived_at": arrived_at,
            "status": "active",
            "expires_at": lease_expires_at + 86400,
        }
        row = {
            "event_id": run_id,
            "arrived_at": arrived_at,
            "run_id": run_id,
            "kind": "crew",
            "root_human_id": user_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "session_id": session_id,
            "lease_generation": lease_generation,
            "lease_expires_at": lease_expires_at,
            "target_kind": target_kind,
            "target_ref": target_ref,
            "is_human_rooted": True,
            "status": "active",
            "expires_at": lease_expires_at + 86400,
        }
        reservation = []
        if creation_update is not None:
            reservation = [
                {
                    "Update": {
                        **creation_update,
                        "UpdateExpression": "SET crew_run_id = :crew_run_id, crew_lease_generation = :crew_generation",
                        "ExpressionAttributeValues": {
                            **creation_update["ExpressionAttributeValues"],
                            ":crew_run_id": run_id,
                            ":crew_generation": lease_generation,
                        },
                    }
                }
            ]
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    *reservation,
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": marker,
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": row,
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException" and any(
                reason.get("Code") == "ConditionalCheckFailed" for reason in exc.response.get("CancellationReasons", [])
            ):
                raise CrewRunConflictError("crew lease already bound") from exc
            raise
        return run_id

    def read_run(self, run_id: str) -> dict | None:
        response = self.table.query(KeyConditionExpression=Key("event_id").eq(run_id), ScanIndexForward=False, ConsistentRead=True, Limit=1)
        return next(iter(response.get("Items", [])), None)

    def revoke_for_lease(self, *, tenant_id: str, session_id: str, lease_generation: int, expected_run_id: str | None = None) -> bool:
        marker_key = {"event_id": f"crew-lease#{tenant_id}#{session_id}#{lease_generation}", "arrived_at": "crew"}
        marker = self.table.get_item(Key=marker_key, ConsistentRead=True).get("Item")
        if marker is None:
            return False
        run_id = marker["run_id"]
        if expected_run_id is not None and run_id != expected_run_id:
            raise CrewRunConflictError("crew lease changed during revocation")
        row_key = {"event_id": run_id, "arrived_at": marker.get("run_arrived_at", "crew")}
        if self.table.get_item(Key=row_key, ConsistentRead=True).get("Item") is None:
            self.table.delete_item(Key=marker_key, ConditionExpression="run_id = :run", ExpressionAttributeValues={":run": run_id})
            return False
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Delete": {
                            "TableName": self.table.name,
                            "Key": row_key,
                            "ConditionExpression": (
                                "#kind = :crew AND tenant_id = :tenant AND session_id = :session AND lease_generation = :generation"
                            ),
                            "ExpressionAttributeNames": {"#kind": "kind"},
                            "ExpressionAttributeValues": {
                                ":crew": "crew",
                                ":tenant": tenant_id,
                                ":session": session_id,
                                ":generation": lease_generation,
                            },
                        }
                    },
                    {
                        "Delete": {
                            "TableName": self.table.name,
                            "Key": marker_key,
                            "ConditionExpression": "run_id = :run",
                            "ExpressionAttributeValues": {":run": run_id},
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException" and any(
                reason.get("Code") == "ConditionalCheckFailed" for reason in exc.response.get("CancellationReasons", [])
            ):
                raise CrewRunConflictError("crew lease changed during revocation") from exc
            raise
        return True


def current_crew_store() -> CrewRunStore:
    from src.budget.run_binding import _get_dynamodb_table
    from src.shared.config import get_settings

    settings = get_settings()
    return CrewRunStore(_get_dynamodb_table(settings.webhook_events_table, settings.aws_region))
