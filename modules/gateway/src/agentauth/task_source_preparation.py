"""Durable attempt-bound preparation of read-only repository source.

Expired owners may repeat bounded GitHub reads. A selected commit and the
initial absolute deadline survive takeover. Source metadata is committed in
the same transaction that checks the live owner, worker poll window and lease.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timedelta

from botocore.exceptions import ClientError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_publication_background import bounded_deadline, pending_receipt, remaining_seconds, timestamp
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize

PREFIX = "SOURCE_PREPARATION#"
LEASE_SECONDS = 45


class TaskSourcePreparation:
    def __init__(self, staging, *, fetch):
        self.staging, self.repository, self.fetch = staging, staging.repository, fetch

    def _task_fences(self, identity):
        task = self.repository.read_task(identity.task_id)
        if (
            not task
            or task["state"] not in {"accepted", "queued", "running", "waiting_for_input"}
            or self.repository._clock() >= datetime.fromisoformat(task["deadline_at"].replace("Z", "+00:00"))
        ):
            raise TaskStoreError("Task no longer admits source preparation")
        return [
            {
                "ConditionCheck": {
                    "TableName": self.repository.table_name,
                    "Key": _serialize({"event_id": task_partition(identity.task_id), "arrived_at": "META"}),
                    "ConditionExpression": (
                        "#version = :version AND runtime_attempt_id = :attempt AND #state = :state AND deadline_at = :deadline AND deadline_at > :now"
                    ),
                    "ExpressionAttributeNames": {"#version": "version", "#state": "state"},
                    "ExpressionAttributeValues": _serialize(
                        {
                            ":version": int(task["version"]),
                            ":attempt": identity.runtime_attempt_id,
                            ":state": task["state"],
                            ":deadline": task["deadline_at"],
                            ":now": self.repository._clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    ),
                }
            },
            *self.repository._authority_condition_checks(snapshot=task, runtime_attempt_id=identity.runtime_attempt_id),
        ]

    def _claim(self, identity, deadline_at):
        binding, _ = self.staging._binding(identity)
        digest = payload_digest(binding)
        key = PREFIX + digest
        now = self.repository._clock()
        current = timestamp(now)
        prior = self.repository._get(task_ops_partition(identity.task_id), key)
        if prior is not None and (prior.get("binding") != binding or prior.get("request_digest") != digest):
            raise TaskStoreError("Task source preparation binding differs")
        if prior is not None:
            remaining_seconds(prior, now)
            if prior["operation_status"] != "pending":
                raise TaskStoreError("Task source preparation stopped")
            # Only an authenticated HTTP poll reaches _claim. The provider
            # owner's renewal loop cannot extend worker authorization itself.
            deadline = datetime.fromisoformat(prior["deadline_at"].replace("Z", "+00:00"))
            authorized_until = timestamp(min(deadline, now + timedelta(seconds=LEASE_SECONDS)))
            self.repository._client.update_item(
                TableName=self.repository.table_name,
                Key=_serialize({"event_id": prior["event_id"], "arrived_at": key}),
                UpdateExpression="SET worker_authorized_until = :until",
                ConditionExpression="request_digest = :digest AND operation_status = :pending AND deadline_at > :now",
                ExpressionAttributeValues=_serialize({":until": authorized_until, ":digest": digest, ":pending": "pending", ":now": current}),
            )
            prior = self.repository._get(task_ops_partition(identity.task_id), key)
            if prior["lease_expires_at"] > current:
                return prior, False
            row = {**prior, "owner_token": str(uuid.uuid4()), "lease_expires_at": authorized_until}
            condition = "owner_token = :owner AND lease_expires_at <= :now AND operation_status = :pending AND deadline_at > :now"
            values = _serialize({":owner": prior["owner_token"], ":now": current, ":pending": "pending"})
        else:
            deadline = bounded_deadline(deadline_at, self.repository.read_task(identity.task_id), now)
            lease = timestamp(min(datetime.fromisoformat(deadline.replace("Z", "+00:00")), now + timedelta(seconds=LEASE_SECONDS)))
            row = {
                "event_id": task_ops_partition(identity.task_id),
                "arrived_at": key,
                "record_type": "TASK_SOURCE_PREPARATION",
                "schema_version": "1.0",
                "binding": binding,
                "request_digest": digest,
                "owner_token": str(uuid.uuid4()),
                "operation_status": "pending",
                "deadline_at": deadline,
                "lease_expires_at": lease,
                "worker_authorized_until": lease,
            }
            condition, values = "attribute_not_exists(event_id)", None
        put = {"TableName": self.repository.table_name, "Item": _serialize(row), "ConditionExpression": condition}
        if values:
            put["ExpressionAttributeValues"] = values
        try:
            self.repository._client.transact_write_items(TransactItems=[{"Put": put}, *self._task_fences(identity)])
        except ClientError:
            # A concurrent replica may have won, or our response may have been
            # lost after committing. Observe the exact pending operation, but
            # never launch after an uncertain claim result. Read-only recovery
            # requires a new authenticated poll after the owner lease expires.
            winner = self.repository._get(task_ops_partition(identity.task_id), key)
            if winner and winner.get("binding") == binding and winner.get("request_digest") == digest and winner.get("operation_status") == "pending":
                remaining_seconds(winner, self.repository._clock())
                return winner, False
            raise TaskStoreError("Task source preparation claim could not be confirmed") from None
        return row, True

    def owner_fence(self, row):
        return {
            "Update": {
                "TableName": self.repository.table_name,
                "Key": _serialize({"event_id": row["event_id"], "arrived_at": row["arrived_at"]}),
                "UpdateExpression": "SET operation_status = :confirmed",
                "ConditionExpression": (
                    "owner_token = :owner AND operation_status = :pending AND lease_expires_at > :now "
                    "AND deadline_at > :now AND worker_authorized_until > :now AND selected_commit = :commit"
                ),
                "ExpressionAttributeValues": _serialize(
                    {
                        ":owner": row["owner_token"],
                        ":pending": "pending",
                        ":now": timestamp(self.repository._clock()),
                        ":commit": row["selected_commit"],
                        ":confirmed": "confirmed",
                    }
                ),
            }
        }

    def check(self, identity, row, *, renew=False, selected_commit=None):
        binding, _ = self.staging._binding(identity)
        if binding != row["binding"]:
            raise TaskStoreError("Task source preparation authority changed")
        now = self.repository._clock()
        current = self.repository._get(row["event_id"], row["arrived_at"])
        if not current or current["owner_token"] != row["owner_token"] or current["operation_status"] != "pending":
            raise TaskStoreError("Task source preparation owner changed")
        remaining_seconds(current, now)
        stamp = timestamp(now)
        if min(current["lease_expires_at"], current["worker_authorized_until"]) <= stamp:
            raise TaskStoreError("Task source preparation lease expired")
        if not renew and selected_commit is None:
            return
        update = "SET lease_expires_at = :lease"
        condition = (
            "owner_token = :owner AND operation_status = :pending AND lease_expires_at > :now "
            "AND deadline_at > :now AND worker_authorized_until > :now"
        )
        values = {
            ":owner": row["owner_token"],
            ":pending": "pending",
            ":now": stamp,
            ":lease": min(timestamp(now + timedelta(seconds=LEASE_SECONDS)), current["deadline_at"], current["worker_authorized_until"]),
        }
        if selected_commit is not None:
            if not isinstance(selected_commit, str) or not re.fullmatch(r"[a-f0-9]{40}", selected_commit):
                raise TaskStoreError("Task source commit invalid")
            update += ", selected_commit = :commit"
            condition += " AND (attribute_not_exists(selected_commit) OR selected_commit = :commit)"
            values[":commit"] = selected_commit
        self.repository._client.update_item(
            TableName=self.repository.table_name,
            Key=_serialize({"event_id": row["event_id"], "arrived_at": row["arrived_at"]}),
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeValues=_serialize(values),
        )
        if selected_commit is not None:
            row["selected_commit"] = selected_commit

    async def request(self, identity, *, attempt, deadline_at, launch):
        if await run_in_threadpool(self.staging.read, identity) is not None:
            return None
        try:
            row, created = await run_in_threadpool(self._claim, identity, deadline_at)
        except (TaskStoreError, ClientError):
            # A concurrent owner may have committed SOURCE between the read
            # and claim. Return only the fully authorized ready counterpart.
            if await run_in_threadpool(self.staging.read, identity) is not None:
                return None
            raise
        receipt = pending_receipt(row, operation="repository-source", attempt=attempt)
        if created:
            launch("source:" + row["request_digest"] + ":" + payload_digest({"owner": row["owner_token"]}), lambda: self._prepare(identity, row))
        return receipt

    async def _prepare(self, identity, row):
        async def reauthorize():
            await run_in_threadpool(self.check, identity, row)

        async def selected(commit):
            await run_in_threadpool(self.check, identity, row, selected_commit=commit)

        async def renew():
            while True:
                await asyncio.sleep(10)
                await run_in_threadpool(self.check, identity, row, renew=True)

        async def prepare():
            archive = await self.fetch(
                frozen=row["binding"]["repository_binding"], selected_commit=row.get("selected_commit"), on_selected=selected, reauthorize=reauthorize
            )
            await reauthorize()
            if archive.commit_sha != row.get("selected_commit"):
                raise TaskStoreError("Task source selected commit changed")
            await run_in_threadpool(self.staging.stage, identity, archive, preparation=self, owner=row)

        # Either renewal failure or preparation completion stops its sibling;
        # no renewal task shares the provider's SQLAlchemy session.
        async with asyncio.timeout(remaining_seconds(row, self.repository._clock())):
            tasks = {asyncio.create_task(prepare()), asyncio.create_task(renew())}
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
