"""Developer completion from detached checks and freshly observed provider state."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from asyncio import CancelledError, timeout
from datetime import datetime, timedelta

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
from src.tasks.records import payload_digest, task_ops_partition
from src.tasks.store import TaskStoreError, _deserialize, _serialize

KEY = "COMPLETION#v1"
PREPARATION_PREFIX = "COMPLETION_PREPARATION#"
OBSERVATION_VALID_SECONDS = 15
MAX_OBSERVATIONS = 16


def require_completion_request(operation, request_digest):
    if (
        operation not in {"repository-completion", "finalize"}
        or (operation == "finalize" and (not isinstance(request_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", request_digest)))
        or (operation == "repository-completion" and request_digest is not None)
    ):
        raise TaskStoreError("Task completion request identity is invalid")


def require_fresh_observation(row, now):
    try:
        if now >= datetime.fromisoformat(row["observation_expires_at"].replace("Z", "+00:00")):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise TaskStoreError("Task completion observation is stale") from None


def completion_policy(repository, task):
    grant = repository._get_authority("TENANT#" + task["scope"]["tenant"], f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
    harness = (grant or {}).get("harness")
    if not harness:
        return "report"
    return json.loads(harness["snapshot"]["definition"])["completionPolicy"]


def required_acceptance(binding, criteria):
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= 100 or any(not isinstance(c, str) or not c.strip() for c in criteria):
        raise TaskStoreError("Developer requires explicit acceptance criteria")
    ids = [hashlib.sha256(f"{index}\0{criterion}".encode()).hexdigest() for index, criterion in enumerate(criteria)]
    mapping = binding.get("acceptance_checks", {})
    checks = {check["name"]: check for check in binding.get("validation_checks", [])}
    for key in ids:
        check = checks.get(mapping.get(key))
        # Only administrator-approved entrypoints in the immutable validation
        # image can certify requirements. Repository-authored checks supplement
        # these, but cannot certify themselves by changing their own assertions.
        if not check or not re.fullmatch(r"/opt/adp-checks/[a-zA-Z0-9_-]+", check["argv"][0]):
            raise TaskStoreError("Requirement lacks an approved detached check")
    return {key: mapping[key] for key in ids}


def operation_digest(repository, task_id):
    rows = []
    for prefix, limit in (("MODEL#", 129), ("TOOL#", 129)):
        response = repository._client.query(
            TableName=repository.table_name,
            KeyConditionExpression="event_id = :pk AND begins_with(arrived_at, :prefix)",
            ExpressionAttributeValues=_serialize({":pk": task_ops_partition(task_id), ":prefix": prefix}),
            ConsistentRead=True,
            Limit=limit,
        )
        if response.get("LastEvaluatedKey"):
            raise TaskStoreError("Completion operation evidence exceeds bound")
        items = [_deserialize(item) for item in response.get("Items", [])]
        if any(item.get("operation_status") != "confirmed" for item in items):
            raise TaskStoreError("Completion operation outcome is unconfirmed")
        rows.extend(items)
    return payload_digest(rows)


class TaskCompletionService:
    def __init__(self, publication, *, observe):
        self.publication, self.repository, self.observe = publication, publication.repository, observe

    def prepare(self, identity):
        task = self.publication.current(identity)
        snapshot = self.repository.read_task(identity.task_id)
        if completion_policy(self.repository, snapshot) != "validated-change":
            raise TaskStoreError("Developer completion policy is not admitted")
        criteria = task["input_payload"].get("acceptance_criteria", [])
        mapping = required_acceptance(task["repository_binding"]["binding"], criteria)
        row = self.publication.read(identity)
        if not row or row.get("operation_status") != "confirmed":
            raise TaskStoreError("Developer publication is not confirmed")
        intent = row["binding"]
        _, binding, digest = self.publication.prepare(
            identity,
            artifact_id=intent["artifact_id"],
            digest=intent["artifact_digest"],
            commit=intent["commit"],
            title=intent["title"],
            body=intent["body"],
        )
        if digest != row["request_digest"] or binding != intent:
            raise TaskStoreError("Publication evidence differs from current attempt")
        # Steering changes requirements. Until a new trusted acceptance mapping is
        # admitted, do not certify the old criteria as covering the amendment.
        from src.tasks.task_commands import TaskCommands

        if any(command.get("kind") == "input" for command in TaskCommands(self.repository).commands(identity.task_id)):
            raise TaskStoreError("Amended developer requirements need renewed acceptance checks")
        return row, mapping, operation_digest(self.repository, identity.task_id)

    async def execute(self, identity, *, operation="repository-completion", request_digest=None):
        require_completion_request(operation, request_digest)
        row, mapping, operations = await run_in_threadpool(self.prepare, identity)
        return await self._observe(identity, row, mapping, operations, finalization_request_digest=request_digest)

    def _claim(self, identity, key, binding, digest, deadline_at):
        task = self.publication.current(identity)
        prior = self.repository._get(task_ops_partition(identity.task_id), key)
        if prior:
            changed = prior.get("binding") != binding or prior.get("request_digest") != digest
            # Report repair can add confirmed model/tool operations after a
            # successful observation. Re-observe the same publication against
            # that new ledger; never adopt an in-flight or failed observation,
            # or change its authority, requirements or publication identity.
            previous_binding = prior.get("binding") or {}
            operations_advanced = (
                prior.get("operation_status") == "confirmed"
                and prior.get("request_digest") == payload_digest(previous_binding)
                and {**previous_binding, "operations_digest": binding["operations_digest"]} == binding
            )
            if changed and not operations_advanced:
                raise TaskStoreError("Completion evidence changed while observing provider")
            if prior.get("operation_status") == "confirmed":
                try:
                    expiry = datetime.fromisoformat(prior["observation_expires_at"].replace("Z", "+00:00"))
                except (KeyError, AttributeError, TypeError, ValueError):
                    raise TaskStoreError("Task completion observation is invalid") from None
                if changed or expiry <= self.publication.clock():
                    return self._refresh_observation(identity, task, prior, binding, digest)
            return prior, False
        row = {
            "event_id": task_ops_partition(identity.task_id),
            "arrived_at": key,
            "record_type": "TASK_COMPLETION_PREPARATION",
            "schema_version": "1.0",
            "binding": binding,
            "request_digest": digest,
            "owner_token": str(uuid.uuid4()),
            "operation_status": "pending",
            "observation_generation": 1,
            "observation_history": [],
            "deadline_at": bounded_deadline(deadline_at, task, self.publication.clock()),
        }
        row["worker_authorized_until"] = worker_authorized_until(row["deadline_at"], self.publication.clock())
        try:
            self.repository._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.repository.table_name,
                            "Item": _serialize(row),
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        },
                    },
                    *self.publication.fences(identity, task),
                ]
            )
        except ClientError:
            prior = self.repository._get(task_ops_partition(identity.task_id), key)
            if prior and prior.get("binding") == binding and prior.get("request_digest") == digest:
                return prior, False
            raise TaskStoreError("Task completion claim could not be confirmed") from None
        return row, True

    def _refresh_observation(self, identity, task, prior, binding, digest):
        """Repeat only provider reads; publication ownership is never reclaimed."""
        now = self.publication.clock()
        require_before_deadline(prior, now)
        generation, history = prior.get("observation_generation"), prior.get("observation_history")
        if (
            not isinstance(generation, int)
            or isinstance(generation, bool)
            or not 1 <= generation < MAX_OBSERVATIONS
            or not isinstance(history, list)
            or len(history) != generation - 1
        ):
            raise TaskStoreError("Task completion observation limit reached")
        row = {key: value for key, value in prior.items() if key not in {"result", "observation_expires_at"}}
        row.update(
            binding=binding,
            request_digest=digest,
            operation_status="pending",
            observation_generation=generation + 1,
            observation_history=[
                *history,
                {
                    "generation": generation,
                    "owner_token": prior["owner_token"],
                    "observation_expires_at": prior["observation_expires_at"],
                    "binding": prior["binding"],
                    "request_digest": prior["request_digest"],
                    "result": prior["result"],
                },
            ],
            owner_token=str(uuid.uuid4()),
            worker_authorized_until=worker_authorized_until(prior["deadline_at"], now),
        )
        try:
            self.repository._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.repository.table_name,
                            "Item": _serialize(row),
                            "ConditionExpression": (
                                "owner_token = :owner AND request_digest = :digest AND operation_status = :confirmed "
                                "AND observation_generation = :generation AND observation_expires_at = :expiry AND deadline_at > :now"
                            ),
                            "ExpressionAttributeValues": _serialize(
                                {
                                    ":owner": prior["owner_token"],
                                    ":digest": prior["request_digest"],
                                    ":confirmed": "confirmed",
                                    ":generation": generation,
                                    ":expiry": prior["observation_expires_at"],
                                    ":now": timestamp(now),
                                }
                            ),
                        }
                    },
                    *self.publication.fences(identity, task),
                ]
            )
        except ClientError:
            current = self.repository._get(prior["event_id"], prior["arrived_at"])
            if current and current.get("binding") == binding and current.get("request_digest") == digest:
                if current.get("owner_token") != prior["owner_token"]:
                    return current, False
            raise TaskStoreError("Task completion observation refresh could not be confirmed") from None
        return row, True

    async def request(self, identity, *, attempt, deadline_at, launch, operation="repository-completion", request_digest=None):
        """Poll a fresh provider observation for this exact completion request.

        Finalization supplies the digest of its complete request body. Its fresh
        observation is separate from the child's earlier completion check. Neither
        a changed request nor changed evidence can adopt an in-flight observation.
        """
        require_completion_request(operation, request_digest)
        publication, mapping, operations = await run_in_threadpool(self.prepare, identity)
        authority = publication["binding"]
        request = {"identity": authority["identity"], "operation": operation, "request_digest": request_digest}
        key = PREPARATION_PREFIX + payload_digest(request)
        binding = {
            "identity": authority["identity"],
            "repository_binding": authority["repository_binding"],
            "request": request,
            "publication_receipt": publication["request_digest"],
            "requirements": mapping,
            "operations_digest": operations,
        }
        digest = payload_digest(binding)
        pending_receipt({"binding": binding, "request_digest": digest, "deadline_at": ""}, operation=operation, attempt=attempt)
        row, created = await run_in_threadpool(self._claim, identity, key, binding, digest, deadline_at)
        require_before_deadline(row, self.publication.clock())
        if row["operation_status"] == "confirmed":
            require_fresh_observation(row, self.publication.clock())
            return row["result"]
        if row["operation_status"] != "pending":
            raise TaskStoreError("Task completion observation failed; reconciliation required")
        if not created:
            task = await run_in_threadpool(self.publication.current, identity)
            fences = await run_in_threadpool(self.publication.fences, identity, task)
            row = await run_in_threadpool(refresh_worker, self.repository, row, self.publication.clock(), fences)
            if row["operation_status"] == "confirmed":
                require_fresh_observation(row, self.publication.clock())
                return row["result"]
        if created:

            async def observe():
                try:
                    async with timeout(remaining_seconds(row, self.publication.clock())):
                        await self._observe(identity, publication, mapping, operations, preparation=row, finalization_request_digest=request_digest)
                except (Exception, CancelledError):
                    await run_in_threadpool(self._failed, row)
                    raise

            try:
                launch("completion:" + digest + ":" + row["owner_token"], observe)
            except Exception:
                await run_in_threadpool(self._failed, row)
                raise TaskStoreError("Task completion was not launched; reconciliation required") from None
        return pending_receipt(row, operation=operation, attempt=attempt)

    def _failed(self, row):
        try:
            self.repository._client.update_item(
                TableName=self.repository.table_name,
                Key=_serialize({"event_id": row["event_id"], "arrived_at": row["arrived_at"]}),
                UpdateExpression="SET operation_status = :failed",
                ConditionExpression="owner_token = :owner AND request_digest = :digest AND operation_status = :pending",
                ExpressionAttributeValues=_serialize(
                    {
                        ":owner": row["owner_token"],
                        ":digest": row["request_digest"],
                        ":pending": "pending",
                        ":failed": "failed",
                    }
                ),
            )
        except Exception:
            pass

    async def _observe(self, identity, row, mapping, operations, *, preparation=None, finalization_request_digest=None):
        async def reauthorize():
            if preparation is not None:
                await run_in_threadpool(require_live_owner, self.repository, preparation, self.publication.clock())
            await run_in_threadpool(self.publication.current, identity)

        await reauthorize()
        observation = await self.observe(
            tenant=identity.tenant,
            task_id=identity.task_id,
            frozen=row["binding"]["repository_binding"],
            receipt=row["result"],
            reauthorize=reauthorize,
        )
        if observation != row["result"]:
            raise TaskStoreError("Current provider state differs from validated publication")
        # Observation freshness begins when the provider checks finish, not when
        # a later poll consumes their receipt. Slow local work cannot extend it.
        observed_until = self.publication.clock() + timedelta(seconds=OBSERVATION_VALID_SECONDS)
        if preparation is not None:
            observed_until = min(observed_until, datetime.fromisoformat(preparation["deadline_at"].replace("Z", "+00:00")))
        current, current_mapping, current_operations = await run_in_threadpool(self.prepare, identity)
        if current != row or current_mapping != mapping or current_operations != operations:
            raise TaskStoreError("Completion evidence changed while observing provider")
        result = {
            "schema_version": "1.0",
            "task_id": identity.task_id,
            "status": "verified",
            "local_head": row["result"]["local_head"],
            "provider_head": row["result"]["provider_head"],
            "tree": row["result"]["tree"],
            "url": row["result"]["url"],
            "requirements": mapping,
            "publication_receipt": row["request_digest"],
            "operations_digest": operations,
        }
        source_scope = row["binding"]["repository_binding"]["binding"]
        if source_scope.get("path_prefixes"):
            result.update(
                source_revision=row["result"]["source_revision"],
                provider_tree=row["result"]["provider_tree"],
                source_path_prefixes=source_scope["path_prefixes"],
            )

        def commit():
            task = self.publication.current(identity)
            item = {
                "event_id": task_ops_partition(identity.task_id),
                "arrived_at": KEY,
                "runtime_attempt_id": identity.runtime_attempt_id,
                "result": result,
                "receipt_id": payload_digest(result),
                "observation_expires_at": timestamp(observed_until),
            }
            if finalization_request_digest is not None:
                item["finalization_request_digest"] = finalization_request_digest
            require_fresh_observation(item, self.publication.clock())
            transactions = [{"Put": {"TableName": self.repository.table_name, "Item": _serialize(item)}}]
            if preparation is not None:
                live = require_live_owner(self.repository, preparation, self.publication.clock())
                transactions.append(
                    {
                        "Put": {
                            "TableName": self.repository.table_name,
                            "Item": _serialize(
                                {
                                    **live,
                                    "operation_status": "confirmed",
                                    "result": {**result, "receipt_id": item["receipt_id"]},
                                    "observation_expires_at": item["observation_expires_at"],
                                }
                            ),
                            "ConditionExpression": (
                                "owner_token = :owner AND request_digest = :digest AND operation_status = :pending "
                                "AND deadline_at > :now AND worker_authorized_until > :now AND observation_generation = :generation"
                            ),
                            "ExpressionAttributeValues": _serialize(
                                {
                                    ":owner": preparation["owner_token"],
                                    ":digest": preparation["request_digest"],
                                    ":pending": "pending",
                                    ":now": timestamp(self.publication.clock()),
                                    ":generation": preparation["observation_generation"],
                                }
                            ),
                        }
                    }
                )
            self.repository._client.transact_write_items(TransactItems=[*transactions, *self.publication.fences(identity, task)])
            return {**result, "receipt_id": item["receipt_id"]}

        return await run_in_threadpool(commit)


def require_completion_receipt(repository, identity, snapshot):
    if "release" in snapshot.get("input_payload", {}).get("inputs", {}):
        from src.agentauth.task_release_completion import require_release_completion

        require_release_completion(repository, identity, snapshot)
        return
    policy = completion_policy(repository, snapshot)
    if policy == "report":
        return
    if policy != "validated-change":
        raise TaskStoreError("Persona completion is not implemented")
    row = repository._get(task_ops_partition(identity.task_id), KEY)
    if (
        not row
        or row.get("runtime_attempt_id") != identity.runtime_attempt_id
        or row.get("receipt_id") != payload_digest(row["result"])
        or row["result"].get("operations_digest") != operation_digest(repository, identity.task_id)
    ):
        raise TaskStoreError("Current developer completion receipt is unavailable")


def completion_finalization_fence(repository, identity, snapshot, request_digest, *, now=None):
    """Consume only the fresh observation for this exact finalization body.

    Add the returned condition to the final Task transaction immediately before
    writing it. Historical receipt consumers do not require a still-live window.
    """
    if "release" in snapshot.get("input_payload", {}).get("inputs", {}):
        require_completion_receipt(repository, identity, snapshot)
        return None
    if completion_policy(repository, snapshot) == "report":
        return None
    require_completion_receipt(repository, identity, snapshot)
    row = repository._get(task_ops_partition(identity.task_id), KEY)
    current_time = utc_now() if now is None else now
    require_fresh_observation(row, current_time)
    if (
        not isinstance(request_digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", request_digest)
        or row.get("finalization_request_digest") != request_digest
    ):
        raise TaskStoreError("Completion observation belongs to a different finalization request")
    return {
        "ConditionCheck": {
            "TableName": repository.table_name,
            "Key": _serialize({"event_id": task_ops_partition(identity.task_id), "arrived_at": KEY}),
            "ConditionExpression": (
                "runtime_attempt_id = :attempt AND receipt_id = :receipt AND finalization_request_digest = :digest "
                "AND observation_expires_at = :expiry AND observation_expires_at > :now"
            ),
            "ExpressionAttributeValues": _serialize(
                {
                    ":attempt": identity.runtime_attempt_id,
                    ":receipt": row["receipt_id"],
                    ":digest": request_digest,
                    ":expiry": row["observation_expires_at"],
                    ":now": timestamp(current_time),
                }
            ),
        }
    }
