"""Small, credential-free contracts for bounded Task publication observations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError

from src.tasks.store import TaskStoreError, _serialize

WORKER_AUTHORIZATION_SECONDS = 45


def utc_now():
    return datetime.now(UTC)


def timestamp(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TaskStoreError("Task operation deadline is invalid")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def bounded_deadline(value, task, now):
    try:
        deadline = min(value, datetime.fromisoformat(task["deadline_at"].replace("Z", "+00:00")))
        if deadline <= now:
            raise ValueError
        return timestamp(deadline)
    except (TypeError, ValueError, KeyError):
        raise TaskStoreError("Task operation deadline is invalid") from None


def require_before_deadline(row, now):
    deadline = row.get("deadline_at")
    try:
        if not isinstance(deadline, str) or now >= datetime.fromisoformat(deadline.replace("Z", "+00:00")):
            raise ValueError
    except (TypeError, ValueError):
        raise TaskStoreError("Task operation deadline elapsed; reconciliation required") from None


def remaining_seconds(row, now):
    require_before_deadline(row, now)
    return (datetime.fromisoformat(row["deadline_at"].replace("Z", "+00:00")) - now).total_seconds()


def worker_authorized_until(deadline_at, now):
    return timestamp(min(datetime.fromisoformat(deadline_at.replace("Z", "+00:00")), now + timedelta(seconds=WORKER_AUTHORIZATION_SECONDS)))


def require_live_owner(repository, row, now):
    require_before_deadline(row, now)
    current = repository._get(row["event_id"], row["arrived_at"])
    if not current or {k: v for k, v in current.items() if k != "worker_authorized_until"} != {
        k: v for k, v in row.items() if k != "worker_authorized_until"
    }:
        raise TaskStoreError("Task background operation ownership changed")
    try:
        until = datetime.fromisoformat(current["worker_authorized_until"].replace("Z", "+00:00"))
        if until <= now or until > datetime.fromisoformat(row["deadline_at"].replace("Z", "+00:00")):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise TaskStoreError("Task worker authorization expired") from None
    return current


def refresh_worker(repository, row, now, fences):
    """An authenticated poll renews liveness, never the operation deadline."""
    require_before_deadline(row, now)
    until = worker_authorized_until(row["deadline_at"], now)
    condition = "owner_token = :owner AND request_digest = :digest AND operation_status = :pending AND deadline_at > :now"
    try:
        repository._client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": repository.table_name,
                        "Key": _serialize({"event_id": row["event_id"], "arrived_at": row["arrived_at"]}),
                        "UpdateExpression": "SET worker_authorized_until = :until",
                        "ConditionExpression": condition,
                        "ExpressionAttributeValues": _serialize(
                            {
                                ":owner": row["owner_token"],
                                ":digest": row["request_digest"],
                                ":pending": "pending",
                                ":until": until,
                                ":now": timestamp(now),
                            }
                        ),
                    }
                },
                *fences,
            ]
        )
    except ClientError:
        current = repository._get(row["event_id"], row["arrived_at"])
        if current and current.get("binding") == row["binding"] and current.get("request_digest") == row["request_digest"]:
            if current.get("operation_status") == "confirmed":
                return current
        raise TaskStoreError("Task worker authorization could not be refreshed") from None
    return {**row, "worker_authorized_until": until}


def pending_receipt(row, *, operation, attempt):
    identity = row["binding"]["identity"]
    expected = {
        "run": {key: identity[key] for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": identity["runtime_attempt_id"],
    }
    if attempt != expected:
        raise TaskStoreError("Task operation attempt differs")
    return {
        "schema_version": "1.0",
        "operation_status": "pending",
        "operation": operation,
        "operation_id": row["request_digest"],
        "attempt": expected,
        "repository_binding": row["binding"]["repository_binding"],
        "deadline_at": row["deadline_at"],
        "retry_after_seconds": 2,
    }
