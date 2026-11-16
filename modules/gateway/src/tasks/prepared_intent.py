"""Permanently retire an unaccepted request key without creating a Task.

The conditional Put uses the same item as the first Put in TaskStore.accept.
Only one can win. The marker has no TTL, work-index fields or executable grant.
Callers must authenticate the owner and journal their replacement before calling.
"""

import re

from botocore.exceptions import BotoCoreError, ClientError

from src.tasks.records import META_SORT_KEY, base_item, idempotency_partition, payload_digest
from src.tasks.store import AcceptanceConditionError, TaskStoreError, _serialize

KIND = "superseded"


class SupersededRequestError(AcceptanceConditionError):
    """A retired request cannot become an executable Task."""


class AcceptedRequestError(TaskStoreError):
    """Acceptance won the race; the original Task must be reconciled."""


def require_live_request(record):
    if record and record.get("record_type") == "TASK_IDEMP" and record.get("idempotency_state") == KIND:
        raise SupersededRequestError("Task request has been superseded")


def retire(repository, *, tenant, principal, idempotency_key, request_digest, replacement_key, correction_digest):
    if (
        not tenant
        or not principal
        or not idempotency_key
        or not replacement_key
        or idempotency_key == replacement_key
        or any(not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None for value in (request_digest, correction_digest))
    ):
        raise TaskStoreError("Invalid prepared request supersession")
    partition = idempotency_partition(tenant=tenant, canonical_principal=principal, idempotency_key=idempotency_key)
    expected = base_item(
        partition=partition,
        sort_key=META_SORT_KEY,
        record_type="TASK_IDEMP",
        scope={"tenant": tenant, "canonical_principal": principal},
    ) | {
        "idempotency_state": KIND,
        "request_digest": request_digest,
        "replacement_key": replacement_key,
        "correction_digest": correction_digest,
    }
    try:
        repository._client.put_item(
            TableName=repository.table_name,
            Item=_serialize(expected),
            ConditionExpression="attribute_not_exists(event_id)",
        )
    except (ClientError, BotoCoreError):
        # A lost reply can follow a successful Put. Never infer success or
        # absence from transport status; compare the exact durable item.
        pass
    saved = repository._read_idempotency(partition)
    if saved == expected:
        return {
            "record_sha256": payload_digest(saved),
            "request_digest": request_digest,
            "replacement_key": replacement_key,
            "correction_digest": correction_digest,
        }
    if saved and saved.get("record_type") == "TASK_IDEMP" and saved.get("idempotency_state") != KIND:
        raise AcceptedRequestError("Original Task request is already accepted")
    if saved is not None:
        raise TaskStoreError("Prepared request supersession conflicts with retained state")
    raise TaskStoreError("Prepared request supersession is unconfirmed")
