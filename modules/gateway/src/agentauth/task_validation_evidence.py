"""Read validation evidence from confirmed Task tools and verified artifact bytes.

A report citation or an arbitrary uploaded artifact cannot become a validation
receipt. Completion adapters supply the current authorized repository head.
"""

from __future__ import annotations

import hashlib
import json
import re

import rfc8785

from src.tasks.records import payload_digest, task_ops_partition
from src.tasks.store import TaskStoreError, _deserialize


def _is_board_milestone_correction(result):
    """Recognize the host's exact no-operation validation progress correction.

    The caller still verifies the journal identity, binding and stored artifact.
    This result is never validation evidence, including when it is the only row.
    """
    return (
        isinstance(result, dict)
        and set(result) == {"schema_version", "status", "code", "tool", "operation_started", "board_revision", "required_status", "message"}
        and result["schema_version"] == "1.0"
        and result["status"] == "blocked"
        and result["code"] == "task_board_update_required"
        and result["tool"] == "validation.run"
        and result["operation_started"] is False
        and type(result["board_revision"]) is int
        and result["board_revision"] >= 1
        and result["required_status"] == "validating"
        and isinstance(result["message"], str)
        and 0 < len(result["message"]) <= 4000
    )


class TaskValidationEvidence:
    def __init__(self, repository, *, artifacts, authorize):
        self.repository = repository
        self.artifacts = artifacts
        self.authorize = authorize

    def read(self, *, identity, commit, tree=None):
        return [self._evidence(result, artifact) for _, result, artifact in self._read(identity=identity, commit=commit, tree=tree)]

    def read_latest(self, *, identity, commit, tree):
        """Publication uses the latest ordered outcome, retaining all history."""
        from src.agentauth.task_validation_selection import latest_validation_results

        entries = self._read(identity=identity, commit=commit, tree=tree)
        latest = latest_validation_results(self.repository, identity=identity, entries=entries)
        self.authorize(identity, "validation.run")
        return [self._evidence(result, artifact) for _, result, artifact in latest]

    @staticmethod
    def _evidence(result, artifact):
        return {
            "check": result["check"],
            "commit": result["commit"],
            "specificationDigest": result["specificationDigest"],
            "environmentDigest": result["environmentDigest"],
            "status": result["status"],
            "receipt": artifact["artifact_id"],
        }

    def _read(self, *, identity, commit, tree=None):
        if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit):
            raise TaskStoreError("Invalid completion commit")
        self.authorize(identity, "validation.run")
        response = self.repository._client.query(
            TableName=self.repository.table_name,
            KeyConditionExpression="event_id = :partition AND begins_with(arrived_at, :prefix)",
            ExpressionAttributeValues={":partition": {"S": task_ops_partition(identity.task_id)}, ":prefix": {"S": "TOOL#"}},
            ConsistentRead=True,
            Limit=129,
        )
        if response.get("LastEvaluatedKey") or len(response.get("Items", [])) > 128:
            raise TaskStoreError("Validation evidence exceeds operation bound")
        evidence = []
        for item in response.get("Items", []):
            row = _deserialize(item)
            if row.get("tool") != "validation.run":
                continue
            verified = self.verify_row(row=row, identity=identity)
            if verified is None:
                continue
            result, artifact = verified
            if result["commit"] == commit:
                if tree is not None and result.get("tree") != tree:
                    raise TaskStoreError("Validation tree differs from publication")
                evidence.append((row, result, artifact))
        self.authorize(identity, "validation.run")
        return evidence

    def verify_row(self, *, row, identity):
        """Verify one confirmed receipt; arbitrary artifact JSON is never authority."""
        if (
            row.get("task_id") != identity.task_id
            or row.get("invocation_id") != identity.invocation_id
            or row.get("generation") != identity.generation
            or row.get("runtime_attempt_id") != identity.runtime_attempt_id
            or row.get("scope") != {"tenant": identity.tenant, "canonical_principal": identity.canonical_principal}
            or row.get("operation_status") != "confirmed"
            or row.get("automatic_replay_permitted") is not False
            or type(row.get("is_error")) is not bool
        ):
            raise TaskStoreError("Validation tool outcome is not confirmed for this attempt")
        binding = {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        if payload_digest(binding) != row.get("request_digest"):
            raise TaskStoreError("Validation tool binding digest differs")
        try:
            arguments = json.loads(row["arguments_json"])
            content = json.loads(row["content"])
            if not isinstance(arguments, dict) or set(arguments) != {"check", "commit"} or set(content) != {"result", "artifact"}:
                raise ValueError()
            result, artifact = content["result"], content["artifact"]
            encoded = rfc8785.dumps(result)
            if len(encoded) != artifact["byte_length"] or hashlib.sha256(encoded).hexdigest() != artifact["content_sha256"]:
                raise ValueError()
            if row["is_error"]:
                from adp_platform_common.task_validation import is_check_rejection

                attempt = {
                    "run": {key: getattr(identity, key) for key in ("task_id", "invocation_id", "generation")},
                    "runtime_attempt_id": identity.runtime_attempt_id,
                }
                if not _is_board_milestone_correction(result) and not is_check_rejection(result, attempt=attempt, payload=arguments):
                    raise ValueError()
            else:
                if (
                    result["check"] != arguments["check"]
                    or result["commit"] != arguments["commit"]
                    or result["status"] not in {"passed", "failed"}
                    or any(not re.fullmatch(r"[a-f0-9]{64}", result[key]) for key in ("specificationDigest", "environmentDigest", "archiveSha256"))
                ):
                    raise ValueError()
                if result["status"] == "passed" and (
                    type(result["exitCode"]) is not int or result["exitCode"] != 0 or result["reason"] != "completed"
                ):
                    raise ValueError()
        except (KeyError, ValueError, TypeError):
            raise TaskStoreError("Validation execution receipt is invalid") from None
        record = self.artifacts.load_artifact(artifact_id=artifact["artifact_id"])
        if (
            not record
            or record.task_id != identity.task_id
            or record.tenant_id != identity.tenant
            or record.owner_principal_id != identity.canonical_principal
            or record.version != 1
            or record.content_type != "application/json"
            or record.content_sha256 != artifact["content_sha256"]
            or self.artifacts.read_artifact(record=record) != encoded
        ):
            raise TaskStoreError("Validation execution artifact is unavailable or differs")
        return None if row["is_error"] else (result, artifact)
