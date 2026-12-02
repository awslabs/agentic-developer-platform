"""Owner-visible validation receipts, projected from the existing tool journal.

This is a read surface, not another authority or journal. A successful tool
transport is not a passed check. Unavailable evidence never becomes success.
"""

from __future__ import annotations

import re
from functools import lru_cache
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError

from src.agentauth.task_validation_evidence import TaskValidationEvidence
from src.tasks.read_store import TaskStoreError as ReadStoreError
from src.tasks.records import task_ops_partition
from src.tasks.store import TaskStoreError, _deserialize

MAX_OPERATIONS = 128
MAX_RESULTS = 32


class ValidationResults:
    def __init__(self, repository, artifacts):
        self.repository, self.artifacts = repository, artifacts
        self.verifier = TaskValidationEvidence(repository, artifacts=self, authorize=lambda *_: None)

    def load_artifact(self, *, artifact_id):
        # Metadata and current Task ownership are always rechecked. Only bytes
        # under an exact immutable binding/digest can be reused across reads.
        record = self.artifacts.load_artifact(artifact_id=artifact_id)
        if record is not None and record.artifact_id != artifact_id:
            raise TaskStoreError("Validation artifact identity differs")
        return record

    @lru_cache(maxsize=128)
    def _read_immutable(self, record):
        return self.artifacts.read_artifact(record=record)

    def read_artifact(self, *, record):
        return self._read_immutable(record)

    def read(self, record):
        identity = SimpleNamespace(
            task_id=record.task_id,
            invocation_id=record.invocation_id,
            generation=record.generation,
            runtime_attempt_id=record.runtime_attempt_id,
            tenant=record.tenant_id,
            canonical_principal=record.owner_principal_id,
        )
        scope = {"tenant": record.tenant_id, "canonical_principal": record.owner_principal_id}
        binding = (record.invocation_id, record.generation, record.runtime_attempt_id)

        def current():
            row = self.repository.read_task(record.task_id)
            if not row or row.get("scope") != scope or (row.get("invocation_id"), row.get("generation"), row.get("runtime_attempt_id")) != binding:
                raise TaskStoreError("Validation projection attempt changed")
            return row

        task = current()
        if "validation.run" not in task.get("tool_grants", []):
            return None
        if record.runtime_attempt_id is None:
            return {"items": [], "omitted_count": 0}
        rows, cursor, seen = [], None, set()
        # DynamoDB may stop at 1 MiB before Limit. Visit bounded pages rather
        # than mistake a partial journal for the absence of a failed check.
        for _ in range(16):
            response = self.repository._client.query(
                TableName=self.repository.table_name,
                KeyConditionExpression="event_id = :partition AND begins_with(arrived_at, :prefix)",
                ExpressionAttributeValues={":partition": {"S": task_ops_partition(record.task_id)}, ":prefix": {"S": "TOOL#"}},
                ConsistentRead=True,
                Limit=MAX_OPERATIONS + 1 - len(rows),
                **({"ExclusiveStartKey": cursor} if cursor else {}),
            )
            rows.extend(_deserialize(item) for item in response.get("Items", []))
            if len(rows) > MAX_OPERATIONS:
                raise TaskStoreError("Validation journal exceeds operation bound")
            cursor = response.get("LastEvaluatedKey")
            if not cursor:
                break
            key = repr(cursor)
            if key in seen:
                raise TaskStoreError("Validation journal cursor repeated")
            seen.add(key)
        else:
            raise TaskStoreError("Validation journal exceeds page bound")

        results, call_ids = [], set()
        for row in rows:
            if row.get("tool") != "validation.run":
                continue
            if row.get("scope") != scope or row.get("task_id") != record.task_id:
                raise TaskStoreError("Validation journal scope differs")
            if (row.get("invocation_id"), row.get("generation"), row.get("runtime_attempt_id")) != binding:
                continue  # Earlier attempts cannot establish this attempt's outcome.
            if row.get("operation_status") in {"pending", "unknown", "rejected"}:
                continue  # No confirmed check outcome to display.
            verified = self.verifier.verify_row(row=row, identity=identity)
            if verified is None:
                continue  # Exact no-operation board correction, not a check.
            result, artifact = verified
            if (
                not isinstance(row.get("call_id"), str)
                or not 1 <= len(row["call_id"]) <= 200
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", result["check"])
                or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", result["commit"])
                or not isinstance(result.get("reason"), str)
                or not 1 <= len(result["reason"]) <= 128
                or not (
                    type(result.get("exitCode")) is int
                    and -2147483648 <= result["exitCode"] <= 2147483647
                    or "exitCode" in result
                    and result["exitCode"] is None
                    and result["status"] == "failed"
                    and result["reason"] in {"timeout", "cancelled", "output_limit"}
                )
                or not isinstance(row.get("completed_at"), str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", row["completed_at"])
                or not re.fullmatch(r"art_[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", artifact["artifact_id"])
            ):
                raise TaskStoreError("Validation summary receipt is invalid")
            if row["call_id"] in call_ids:
                raise TaskStoreError("Validation journal repeats a call")
            call_ids.add(row["call_id"])
            results.append(
                {
                    "call_id": row["call_id"],
                    "check": result["check"],
                    "commit": result["commit"],
                    "status": result["status"],
                    "reason": result["reason"],
                    "exit_code": result["exitCode"],
                    "completed_at": row["completed_at"],
                    "evidence": {"artifact_id": artifact["artifact_id"], "content_sha256": artifact["content_sha256"]},
                }
            )
        current()  # A slow object read cannot carry status across an attempt change.
        results.sort(key=lambda item: (item["completed_at"], item["call_id"]))
        return {"items": results[-MAX_RESULTS:], "omitted_count": max(0, len(results) - MAX_RESULTS)}


def snapshot(store, record):
    """Enrich an authorized read without making Task status depend on S3 health."""
    reader = getattr(store, "read_validation_results", None)
    if reader is None:
        return None  # Backward-compatible adapters do not fabricate an inventory.
    identity = {
        "task_id": record.task_id,
        "invocation_id": record.invocation_id,
        "generation": record.generation,
        "runtime_attempt_id": record.runtime_attempt_id,
        "observed_sequence": record.latest_sequence,
        "task_version": record.version,
    }
    try:
        result = reader(record)
        return {**identity, "status": "available", **result} if result is not None else None
    except (TaskStoreError, ReadStoreError, BotoCoreError, ClientError, KeyError, TypeError, ValueError):
        return {**identity, "status": "unavailable", "items": [], "omitted_count": 0}


def for_record(projection, record):
    if projection is None:
        return None
    identity = {
        "task_id": record.task_id,
        "invocation_id": record.invocation_id,
        "generation": record.generation,
        "runtime_attempt_id": record.runtime_attempt_id,
    }
    if any(projection[key] != value for key, value in identity.items()):
        return {
            **identity,
            "observed_sequence": record.latest_sequence,
            "task_version": record.version,
            "status": "unavailable",
            "items": [],
            "omitted_count": 0,
        }
    return projection
