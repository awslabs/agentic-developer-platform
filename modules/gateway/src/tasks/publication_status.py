"""Owner-visible, attempt-bound diagnostics from the existing publication journal."""

from __future__ import annotations

from botocore.exceptions import BotoCoreError, ClientError

from src.agentauth.task_publication_diagnostics import PublicationDiagnostic
from src.tasks.read_store import TaskStoreError as ReadStoreError
from src.tasks.records import payload_digest, task_authority_partition, task_ops_partition, task_run_grant_sort_key
from src.tasks.store import TaskStoreError, WorkBindingError, _protected_grant_digest


def identity(record):
    return {
        "task_id": record.task_id,
        "invocation_id": record.invocation_id,
        "generation": record.generation,
        "runtime_attempt_id": record.runtime_attempt_id,
    }


def read(repository, record):
    expected = {**identity(record), "tenant": record.tenant_id, "canonical_principal": record.owner_principal_id}

    def current():
        task = repository.read_task(record.task_id)
        if (
            not task
            or task.get("scope") != {"tenant": record.tenant_id, "canonical_principal": record.owner_principal_id}
            or any(task.get(key) != value for key, value in identity(record).items() if key != "task_id")
        ):
            raise TaskStoreError("Publication projection attempt changed")
        if "change.create" not in task.get("tool_grants", []) or record.runtime_attempt_id is None:
            return task
        # Native META stores the grant digest, not the repository binding. Read
        # the exact protected grant; do not require executable authority merely
        # to display historical diagnostics for a terminal Task.
        grant = repository._get_authority(
            task_authority_partition(record.tenant_id),
            task_run_grant_sort_key(invocation_id=record.invocation_id, generation=record.generation),
        )
        if (
            not grant
            or grant.get("record_type") != "TASK_RUN_GRANT"
            or grant.get("schema_version") != "1.0"
            or any(grant.get(key) != value for key, value in expected.items())
            or grant.get("tool_grants", []) != task.get("tool_grants", [])
            or _protected_grant_digest(grant) != task.get("grant_digest")
        ):
            raise TaskStoreError("Publication projection grant differs")
        return {**task, "repository_binding": grant.get("repository_binding")}

    task = current()
    if "change.create" not in task.get("tool_grants", []) or record.runtime_attempt_id is None:
        return None
    row = repository._get(task_ops_partition(record.task_id), "PUBLICATION#v1")
    if row is None:
        return None
    binding = row.get("binding", {})
    if (
        not isinstance(binding, dict)
        or row.get("record_type") != "TASK_PUBLICATION"
        or row.get("schema_version") != "1.0"
        or binding.get("identity") != expected
        or binding.get("repository_binding") != task.get("repository_binding")
        or row.get("request_digest") != payload_digest(binding)
        or row.get("automatic_replay_permitted") is not False
    ):
        raise TaskStoreError("Publication projection binding differs")
    if row.get("operation_status") != "unknown":
        return None  # A diagnostic is not a substitute for a publication receipt.
    diagnostic = row.get("failure_diagnostic")
    if diagnostic is not None:
        diagnostic = PublicationDiagnostic.model_validate(diagnostic).model_dump()
    if current().get("repository_binding") != task.get("repository_binding"):
        raise TaskStoreError("Publication projection repository changed")
    return {"operation_status": "unknown", "failure_diagnostic": diagnostic}


def unavailable(record):
    return {
        **identity(record),
        "status": "unavailable",
        "operation_status": None,
        "automatic_replay_permitted": False,
        "failure_diagnostic": None,
    }


def snapshot(store, record):
    reader = getattr(store, "read_publication_status", None)
    if reader is None:
        return None
    try:
        result = reader(record)
        return {**identity(record), "status": "available", "automatic_replay_permitted": False, **result} if result is not None else None
    except (TaskStoreError, WorkBindingError, ReadStoreError, BotoCoreError, ClientError, KeyError, TypeError, ValueError):
        return unavailable(record)


def for_record(projection, record):
    if projection is None:
        return None
    return unavailable(record) if any(projection[key] != value for key, value in identity(record).items()) else projection
