"""Durable, bounded retention of a terminal Task's immutable artifacts.

The terminal transaction records the inventory before releasing capacity. Each
subsequent transaction advances its cursor together with at most 99 artifacts.
Neither the parent nor its idempotency receipt expires until this work finishes.
Recovery uses the same inventory to remove TTLs, under the opposite parent fence.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from src.tasks.records import META_SORT_KEY, payload_digest, task_artifact_partition, task_partition
from src.tasks.store import CONTENT_RETENTION_DAYS, TOMBSTONE_RETENTION_DAYS, TaskStoreError, _is_conditional_failure, _serialize

TERMINAL = frozenset({"completed", "failed", "cancelled"})
_BINDING_FIELDS = ("version", "content_type", "size_bytes", "object_key", "binding_state", "artifact_kind")


def _integer(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def artifact_binding(artifact_id: str, row: dict) -> dict:
    return {
        "artifact_id": artifact_id,
        "content_sha256": row["content_sha256"],
        "metadata": {field: row[field] for field in _BINDING_FIELDS if field in row},
    }


def artifact_update(repository, snapshot: dict, binding: dict, *, hold: bool) -> dict:
    """Never recreate missing metadata or touch a changed/foreign artifact."""
    names = {"#scope": "scope"}
    values = {":task": snapshot["task_id"], ":scope": snapshot["scope"], ":hash": binding["content_sha256"]}
    condition = "task_id = :task AND #scope = :scope AND content_sha256 = :hash"
    for index, field in enumerate(_BINDING_FIELDS):
        names[f"#b{index}"] = field
        if field in binding["metadata"]:
            values[f":b{index}"] = binding["metadata"][field]
            condition += f" AND #b{index} = :b{index}"
        else:
            condition += f" AND attribute_not_exists(#b{index})"
    expression = "REMOVE expires_at"
    if not hold:
        expression = "SET terminal_at = :terminal, expires_at = :expires"
        values.update({":terminal": snapshot["terminal_at"], ":expires": snapshot["content_expires_at"]})
    return {
        "Update": {
            "TableName": repository.table_name,
            "Key": _serialize({"event_id": task_artifact_partition(binding["artifact_id"]), "arrived_at": META_SORT_KEY}),
            "UpdateExpression": expression,
            "ConditionExpression": condition,
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": _serialize(values),
        }
    }


def validate_retention_marker(snapshot: dict) -> dict:
    marker = snapshot["artifact_retention"]
    try:
        inventory = marker["inventory"]
        ids = [entry["artifact_id"] for entry in inventory]
        for entry in inventory:
            task_artifact_partition(entry["artifact_id"])
            if (
                set(entry) != {"artifact_id", "content_sha256", "metadata"}
                or not isinstance(entry["metadata"], dict)
                or not set(entry["metadata"]).issubset(_BINDING_FIELDS)
                or not isinstance(entry["content_sha256"], str)
                or len(entry["content_sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in entry["content_sha256"])
            ):
                raise ValueError("invalid artifact binding")
        terminal = datetime.fromisoformat(marker["terminal_at"].replace("Z", "+00:00"))
        parent_ids = (
            set(snapshot.get("artifact_ids", []))
            | set(snapshot.get("result_artifact_ids", []))
            | set(snapshot.get("committed_result_refs", []))
            | set((snapshot.get("result") or {}).get("artifact_ids", []))
        )
        valid = (
            _integer(marker["schema_version"])
            and marker["schema_version"] == 1
            and marker["status"] in {"pending", "complete", "holding", "held"}
            and isinstance(inventory, list)
            and ids == sorted(set(ids))
            and (set(ids) == parent_ids or snapshot.get("history_expired"))
            and payload_digest(inventory) == marker["inventory_digest"]
            and _integer(marker["next_index"])
            and 0 <= int(marker["next_index"]) <= len(inventory)
            and marker["terminal_at"] == snapshot["terminal_at"]
            and terminal.tzinfo is not None
            and _integer(marker["content_expires_at"])
            and marker["content_expires_at"] == snapshot["content_expires_at"]
            and marker["content_expires_at"] == int((terminal + timedelta(days=CONTENT_RETENTION_DAYS)).timestamp())
            and _integer(marker["tombstone_expires_at"])
            and marker["tombstone_expires_at"] == int((terminal + timedelta(days=TOMBSTONE_RETENTION_DAYS)).timestamp())
            and (marker["status"] not in {"complete", "held"} or int(marker["next_index"]) == len(inventory))
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise TaskStoreError("Task artifact retention inventory is invalid")
    return marker


class ArtifactRetention:
    def __init__(self, repository):
        self.repo = repository

    _marker = staticmethod(validate_retention_marker)

    def _parent(self, snapshot: dict, next_marker: dict, *, complete: bool = False) -> dict:
        names = {
            "#version": "version",
            "#state": "state",
            "#scope": "scope",
            "#retention": "artifact_retention",
            "#retention_status": "status",
        }
        values: dict[str, Any] = {
            ":version": int(snapshot["version"]),
            ":state": snapshot["state"],
            ":scope": snapshot["scope"],
            ":invocation": snapshot["invocation_id"],
            ":generation": int(snapshot["generation"]),
            ":terminal": snapshot["terminal_at"],
            ":digest": snapshot["finalize_digest"],
            ":prior": snapshot["artifact_retention"],
            ":next_status": next_marker["status"],
            ":next_index": next_marker["next_index"],
            ":recovery": snapshot.get("recovery_required", False),
        }
        condition = (
            "#version = :version AND #state = :state AND #scope = :scope AND invocation_id = :invocation "
            "AND generation = :generation AND terminal_at = :terminal AND finalize_digest = :digest "
            "AND #retention = :prior AND recovery_required = :recovery"
        )
        if snapshot.get("runtime_attempt_id") is not None:
            condition += " AND runtime_attempt_id = :attempt"
            values[":attempt"] = snapshot["runtime_attempt_id"]
        else:
            condition += " AND (attribute_not_exists(runtime_attempt_id) OR attribute_type(runtime_attempt_id, :null))"
            values[":null"] = "NULL"
        expression = "SET #retention.#retention_status = :next_status, #retention.next_index = :next_index"
        if complete:
            expression += ", expires_at = :expires"
            values[":expires"] = next_marker["tombstone_expires_at"]
        else:
            expression += " REMOVE expires_at"
        return {
            "Update": {
                "TableName": self.repo.table_name,
                "Key": _serialize({"event_id": task_partition(snapshot["task_id"]), "arrived_at": META_SORT_KEY}),
                "UpdateExpression": expression,
                "ConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": _serialize(values),
            }
        }

    def _idempotency(self, snapshot: dict, *, complete: bool) -> dict:
        values = {":task": snapshot["task_id"], ":digest": snapshot["request_digest"], ":terminal": snapshot["terminal_at"]}
        expression = "REMOVE expires_at"
        if complete:
            expression = "SET expires_at = :expires"
            values[":expires"] = snapshot["artifact_retention"]["tombstone_expires_at"]
        return {
            "Update": {
                "TableName": self.repo.table_name,
                "Key": _serialize({"event_id": snapshot["idempotency_partition"], "arrived_at": META_SORT_KEY}),
                "UpdateExpression": expression,
                "ConditionExpression": "task_id = :task AND request_digest = :digest AND terminal_at = :terminal",
                "ExpressionAttributeValues": _serialize(values),
            }
        }

    def reconcile(self, task_id: str) -> dict:
        """Resume only retention; never re-finalize, execute, or release capacity."""
        conflicts = 0
        while True:
            snapshot = self.repo.read_task(task_id)
            if snapshot is None or snapshot.get("state") not in TERMINAL:
                raise TaskStoreError("Task artifact retention requires a terminal Task")
            if "artifact_retention" not in snapshot:
                return snapshot  # Legacy terminal records retain their existing rules.
            marker = self._marker(snapshot)
            hold = snapshot.get("recovery_required", False)
            if (marker["status"] == "complete" and not hold) or (marker["status"] == "held" and hold):
                return snapshot
            if not hold and marker["status"] in {"holding", "held"}:
                raise TaskStoreError("Task artifact recovery hold requires explicit reconciliation")
            if hold and marker["status"] not in {"holding", "held"}:
                transaction = [self._parent(snapshot, marker | {"status": "holding", "next_index": 0}), self._idempotency(snapshot, complete=False)]
            else:
                if hold:
                    # A previous recovery latch may have stopped while clearing
                    # event/turn content. Complete that work before declaring held.
                    self.repo._clear_recovery_content_ttls(task_id)
                start = int(marker["next_index"])
                batch = marker["inventory"][start : start + 99]
                if batch:
                    transaction = [self._parent(snapshot, marker | {"next_index": start + len(batch)})]
                    transaction.extend(artifact_update(self.repo, snapshot, binding, hold=hold) for binding in batch)
                else:
                    transaction = [
                        self._parent(snapshot, marker | {"status": "held" if hold else "complete"}, complete=not hold),
                        self._idempotency(snapshot, complete=not hold),
                    ]
            try:
                self.repo._client.transact_write_items(TransactItems=transaction)
                conflicts = 0
            except (ClientError, BotoCoreError) as exc:
                if isinstance(exc, ClientError) and _is_conditional_failure(exc) and conflicts < 2:
                    conflicts += 1
                    continue  # Fresh parent/version/cursor and recovery fence.
                raise TaskStoreError("Task artifact retention could not be confirmed") from exc
