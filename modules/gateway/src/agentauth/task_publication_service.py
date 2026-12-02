"""Attempt-fenced, at-most-once Task publication from protected validation evidence."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from asyncio import CancelledError, timeout

import rfc8785
from botocore.exceptions import ClientError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_publication_background import (
    bounded_deadline,
    pending_receipt,
    refresh_worker,
    remaining_seconds,
    require_before_deadline,
    require_live_owner,
    timestamp,
    utc_now,
    worker_authorized_until,
)
from src.agentauth.task_publication_diagnostics import failure_diagnostic
from src.agentauth.task_repository_policy import TaskValidationCheck
from src.agentauth.task_repository_publication import TaskChangeManifest, publication_url
from src.agentauth.task_repository_scope import selected
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize

KEY = "PUBLICATION#v1"
PERMISSIONS = ("repository.read", "repository.write", "validation.run", "change.create")


class TaskPublicationService:
    def __init__(self, repository, *, artifacts, staging, validations, authorize, publisher, clock=utc_now):
        self.repository, self.artifacts, self.staging = repository, artifacts, staging
        self.validations, self.authorize, self.publisher = validations, authorize, publisher
        self.clock = clock

    def current(self, identity):
        responses = [self.authorize(identity, permission) for permission in PERMISSIONS]
        task = responses[0]["task"]
        if any(response["task"] != task for response in responses[1:]):
            raise TaskStoreError("Task publication authority changed")
        if not task.get("repository_binding", {}).get("binding", {}).get("validation_checks"):
            raise TaskStoreError("Task publication has no required validation checks")
        return task

    def read(self, identity):
        return self.repository._get(task_ops_partition(identity.task_id), KEY)

    def prepare(self, identity, *, artifact_id, digest, commit, title, body):
        task = self.current(identity)
        artifact = self.artifacts.load_artifact(artifact_id=artifact_id)
        if (
            not artifact
            or artifact.task_id != identity.task_id
            or artifact.tenant_id != identity.tenant
            or artifact.owner_principal_id != identity.canonical_principal
            or artifact.version != 1
            or artifact.content_type != "application/json"
            or artifact.content_sha256 != digest
        ):
            raise TaskStoreError("Task publication artifact authority differs")
        raw = self.artifacts.read_artifact(record=artifact)
        if len(raw) > 262144 or hashlib.sha256(raw).hexdigest() != digest:
            raise TaskStoreError("Task publication artifact integrity differs")
        try:
            manifest = TaskChangeManifest.model_validate(json.loads(raw))
            manifest.file_changes()
        except (ValueError, TypeError):
            raise TaskStoreError("Task publication manifest invalid") from None
        binding = task["repository_binding"]["binding"]
        if manifest.local_head != commit or any(getattr(manifest, name) != binding[name] for name in ("provider", "repository", "repository_id")):
            raise TaskStoreError("Task publication repository or local commit differs")
        if binding.get("path_prefixes") and (
            manifest.source_revision != binding["source_revision"]
            or any(not selected(change.path, binding["path_prefixes"]) for change in manifest.changes)
        ):
            raise TaskStoreError("Task publication exceeds enrolled source scope")
        source = self.staging.read(identity)
        if not source or source["commit"] != manifest.source_revision:
            raise TaskStoreError("Task publication source differs from staged source")
        evidence = self.validations.read_latest(identity=identity, commit=commit, tree=manifest.tree)
        for raw_check in binding["validation_checks"]:
            check = TaskValidationCheck.model_validate(raw_check).model_dump()
            expected = hashlib.sha256(rfc8785.dumps(check)).hexdigest()
            matching = [row for row in evidence if row["check"] == check["name"] and row["specificationDigest"] == expected]
            if not matching or any(row["status"] != "passed" for row in matching):
                raise TaskStoreError("Task publication lacks passed configured checks")
        if not isinstance(title, str) or not title.strip() or len(title) > 255 or not isinstance(body, str) or len(body.encode()) > 16384:
            raise TaskStoreError("Task publication description exceeds bound")
        binding = {
            "identity": {
                key: getattr(identity, key)
                for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id", "tenant", "canonical_principal")
            },
            "repository_binding": task["repository_binding"],
            "artifact_id": artifact_id,
            "artifact_digest": digest,
            "commit": commit,
            "title": title,
            "body": body,
        }
        if task.get("publication_target") is not None:
            from src.agentauth.task_publication_target import validate_target

            binding["publication_target"] = validate_target(task["publication_target"])
        return manifest.model_dump(), binding, payload_digest(binding)

    def fences(self, identity, task):
        snapshot = self.repository.read_task(identity.task_id)
        if int(snapshot["version"]) != int(task["version"]):
            raise TaskStoreError("Task changed before publication transaction")
        return [
            {
                "ConditionCheck": {
                    "TableName": self.repository.table_name,
                    "Key": _serialize({"event_id": task_partition(identity.task_id), "arrived_at": "META"}),
                    "ConditionExpression": "#version = :version AND runtime_attempt_id = :attempt",
                    "ExpressionAttributeNames": {"#version": "version"},
                    "ExpressionAttributeValues": _serialize({":version": int(task["version"]), ":attempt": identity.runtime_attempt_id}),
                }
            },
            *self.repository._authority_condition_checks(snapshot=snapshot, runtime_attempt_id=identity.runtime_attempt_id),
        ]

    def claim(self, identity, binding, digest, *, deadline_at=None):
        task = self.current(identity)
        prior = self.read(identity)
        if prior:
            if prior.get("request_digest") != digest or prior.get("binding") != binding:
                raise TaskStoreError("Task already has a different publication intent")
            return prior, False
        row = {
            "event_id": task_ops_partition(identity.task_id),
            "arrived_at": KEY,
            "record_type": "TASK_PUBLICATION",
            "schema_version": "1.0",
            "binding": binding,
            "request_digest": digest,
            "operation_status": "pending",
            "automatic_replay_permitted": False,
            "owner_token": str(uuid.uuid4()),
        }
        if deadline_at is not None:
            row["deadline_at"] = bounded_deadline(deadline_at, task, self.clock())
            row["worker_authorized_until"] = worker_authorized_until(row["deadline_at"], self.clock())
        try:
            self.repository._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.repository.table_name,
                            "Item": _serialize(row),
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        }
                    },
                    *self.fences(identity, task),
                ]
            )
        except ClientError:
            prior = self.read(identity)
            if prior and prior.get("request_digest") == digest and prior.get("binding") == binding:
                return prior, False
            raise TaskStoreError("Task publication claim could not be confirmed") from None
        return row, True

    def settle(self, identity, row, result):
        task = self.current(identity)
        if "deadline_at" in row:
            current = require_live_owner(self.repository, row, self.clock())
        else:
            current = self.read(identity)
            if current != row:
                raise TaskStoreError("Task publication ownership changed")
        updated = {**current, "operation_status": "confirmed", "result": result}
        condition = "owner_token = :owner AND request_digest = :digest AND operation_status = :pending"
        values = {":owner": row["owner_token"], ":digest": row["request_digest"], ":pending": "pending"}
        if "deadline_at" in row:
            condition += " AND deadline_at > :now AND worker_authorized_until > :now"
            values[":now"] = timestamp(self.clock())
        self.repository._client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": self.repository.table_name,
                        "Item": _serialize(updated),
                        "ConditionExpression": condition,
                        "ExpressionAttributeValues": _serialize(values),
                    }
                },
                *self.fences(identity, task),
            ]
        )
        return updated

    async def execute(self, identity, *, artifact_id, digest, commit, title, body):
        manifest, binding, fingerprint = await run_in_threadpool(
            self.prepare, identity, artifact_id=artifact_id, digest=digest, commit=commit, title=title, body=body
        )
        row, created = await run_in_threadpool(self.claim, identity, binding, fingerprint)
        if not created:
            # Unknown/pending effects require separate read-only reconciliation,
            # never another publish call. Confirmed receipts are immutable history;
            # completion must also read the current provider head.
            if row["operation_status"] != "confirmed":
                raise TaskStoreError("Task publication outcome unconfirmed; do not replay")
            return {**row["result"], "receipt_id": fingerprint}

        return await self._publish(identity, manifest, binding, fingerprint, row)

    async def request(self, identity, *, attempt, deadline_at, launch, **arguments):
        """Start once, or poll the same durable intent without repeating effects.

        The route supplies a tracked launcher and a publisher that opens its own
        database session and reauthenticates its copied, in-memory workload proof.
        A failed or vanished owner is never replaced, even after its deadline.
        """
        manifest, binding, fingerprint = await run_in_threadpool(self.prepare, identity, **arguments)
        # Validate the transport binding before claiming or scheduling work.
        pending_receipt(
            {"binding": binding, "request_digest": fingerprint, "deadline_at": ""},
            operation="repository-publication",
            attempt=attempt,
        )
        row, created = await run_in_threadpool(self.claim, identity, binding, fingerprint, deadline_at=deadline_at)
        if row["operation_status"] == "confirmed":
            return {**row["result"], "receipt_id": fingerprint}
        if row["operation_status"] != "pending" or "deadline_at" not in row:
            raise TaskStoreError("Task publication outcome unconfirmed; do not replay")
        require_before_deadline(row, self.clock())
        if not created:
            task = await run_in_threadpool(self.current, identity)
            fences = await run_in_threadpool(self.fences, identity, task)
            row = await run_in_threadpool(refresh_worker, self.repository, row, self.clock(), fences)
            if row["operation_status"] == "confirmed":
                return {**row["result"], "receipt_id": fingerprint}
        if created:

            async def publish():
                try:
                    async with timeout(remaining_seconds(row, self.clock())):
                        await self._publish(identity, manifest, binding, fingerprint, row)
                except (Exception, CancelledError) as error:
                    await run_in_threadpool(self._unknown, identity, row, error)
                    raise

            try:
                launch("publication:" + fingerprint, publish)
            except Exception as error:
                await run_in_threadpool(self._unknown, identity, row, error)
                raise TaskStoreError("Task publication was not launched; reconciliation required") from None
        return pending_receipt(row, operation="repository-publication", attempt=attempt)

    def _unknown(self, identity, row, error=None):
        # Recording an uncertain outcome cannot grant authority or perform a
        # provider effect. Keep even a revoked attempt's no-replay journal.
        try:
            self.repository._client.update_item(
                TableName=self.repository.table_name,
                Key=_serialize({"event_id": task_ops_partition(identity.task_id), "arrived_at": KEY}),
                UpdateExpression="SET operation_status = :unknown, failure_diagnostic = :diagnostic",
                ConditionExpression="owner_token = :owner AND request_digest = :digest AND operation_status = :pending",
                ExpressionAttributeValues=_serialize(
                    {
                        ":owner": row["owner_token"],
                        ":digest": row["request_digest"],
                        ":pending": "pending",
                        ":unknown": "unknown",
                        ":diagnostic": failure_diagnostic(error),
                    }
                ),
            )
        except Exception:
            # Pending is equally non-replayable if durable failure recording is
            # unavailable. Never replace the authoritative provider exception.
            pass

    async def _publish(self, identity, manifest, binding, fingerprint, row):
        async def reauthorize():
            if "deadline_at" in row:
                await run_in_threadpool(require_live_owner, self.repository, row, self.clock())
            else:
                current = await run_in_threadpool(self.read, identity)
                if current != row:
                    raise TaskStoreError("Task publication ownership changed")
            task = await run_in_threadpool(self.current, identity)
            if task["repository_binding"] != binding["repository_binding"]:
                raise TaskStoreError("Task publication repository changed")
            if task.get("publication_target") != binding.get("publication_target"):
                raise TaskStoreError("Task publication destination changed")

        await reauthorize()
        result = await self.publisher(
            tenant=identity.tenant,
            task_id=identity.task_id,
            frozen=binding["repository_binding"],
            manifest=manifest,
            title=binding["title"],
            body=binding["body"],
            reauthorize=reauthorize,
            **({"repair_target": binding["publication_target"]} if binding.get("publication_target") else {}),
        )
        # Publication adapter is trusted, but malformed/misbound receipts must not
        # become durable completion evidence.
        expected = {
            "schema_version": "1.0",
            "task_id": identity.task_id,
            "provider": manifest["provider"],
            "repository_id": manifest["repository_id"],
            "source_revision": manifest["source_revision"],
            "local_head": binding["commit"],
            "tree": manifest["tree"],
            "state": "open",
            "draft": False,
        }
        from src.agentauth.task_publication_target import publication_branch

        if (
            not isinstance(result, dict)
            or any(result.get(k) != v for k, v in expected.items())
            or not re.fullmatch(r"[a-f0-9]{40}", str(result.get("provider_head", "")))
            or result.get("branch") != publication_branch(identity.task_id, binding.get("publication_target"))
            or result.get("repair_target") != binding.get("publication_target")
            or (binding.get("publication_target") is not None and result.get("number") != binding["publication_target"]["publication"]["number"])
            or type(result.get("number")) is not int
            or result["number"] < 1
            or result.get("url") != publication_url(binding["repository_binding"]["binding"], result["number"])
            or (
                binding["repository_binding"]["binding"].get("path_prefixes")
                and not re.fullmatch(r"[a-f0-9]{40}", str(result.get("provider_tree", "")))
            )
        ):
            raise TaskStoreError("Task publication result identity differs; outcome unknown")
        await run_in_threadpool(self.settle, identity, row, result)
        return {**result, "receipt_id": fingerprint}
