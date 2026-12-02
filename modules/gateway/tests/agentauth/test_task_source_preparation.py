"""Source work survives short requests without extending ownership or authority."""

# ruff: noqa: F811
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError

from src.agentauth.task_source_preparation import TaskSourcePreparation
from src.tasks.records import task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_source_staging import staging  # noqa: F401
from tests.tasks.test_store import NOW, client  # noqa: F401
from tests.tasks.test_store import concurrent_store as store  # noqa: F401


def context(s, monkeypatch):
    now = [NOW]
    monkeypatch.setattr(s.service.repository, "_clock", lambda: now[0])
    attempt = {
        "run": {key: getattr(s.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": s.identity.runtime_attempt_id,
    }
    jobs = []
    arguments = {"attempt": attempt, "deadline_at": NOW + timedelta(minutes=5), "launch": lambda key, work: jobs.append(work)}
    return now, jobs, arguments


@pytest.mark.asyncio
async def test_provider_work_outlives_request_and_polls_preserve_exact_contract(staging, monkeypatch):
    s = staging
    now, jobs, arguments = context(s, monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()
    # The controlled clock drives protocol deadlines. This wall-clock limit is
    # only a hang guard; the real thread-pool/Moto writes need CI scheduling room.
    guard_seconds = 10

    async def fetch(**kwargs):
        await kwargs["on_selected"](s.archive.commit_sha)
        started.set()
        await release.wait()
        await kwargs["reauthorize"]()
        return s.archive

    service = TaskSourcePreparation(s.service, fetch=fetch)
    pending = await asyncio.wait_for(service.request(s.identity, **arguments), guard_seconds)
    assert len(jobs) == 1 and s.service.read(s.identity) is None
    worker = asyncio.create_task(jobs[0]())
    await asyncio.wait_for(started.wait(), guard_seconds)
    # More than the worker's25s HTTP timeout elapses while the provider is
    # still preparing. A different service instance handles this fresh poll.
    now[0] += timedelta(seconds=30)
    other = TaskSourcePreparation(s.service, fetch=AsyncMock(side_effect=AssertionError("duplicate provider fetch")))
    assert await asyncio.wait_for(other.request(s.identity, **arguments), guard_seconds) == pending
    assert len(jobs) == 1
    release.set()
    await asyncio.wait_for(worker, guard_seconds)
    ready = s.service.read(s.identity)
    assert ready["commit"] == s.archive.commit_sha
    preparation = s.service.repository._get(task_ops_partition(s.identity.task_id), "SOURCE_PREPARATION#" + pending["operation_id"])
    assert preparation["operation_status"] == "confirmed"
    assert preparation["deadline_at"] == pending["deadline_at"]
    assert await other.request(s.identity, **arguments) is None


@pytest.mark.asyncio
async def test_expired_owner_takeover_preserves_selected_commit_and_deadline(staging, monkeypatch):
    s = staging
    now, _, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    first, created = service._claim(s.identity, arguments["deadline_at"])
    assert created
    service.check(s.identity, first, selected_commit=s.archive.commit_sha)
    now[0] += timedelta(seconds=46)
    second, created = service._claim(s.identity, arguments["deadline_at"] + timedelta(minutes=10))
    assert created and first["owner_token"] != second["owner_token"]
    assert second["selected_commit"] == first["selected_commit"]
    assert second["deadline_at"] == first["deadline_at"]
    with pytest.raises(TaskStoreError, match="owner changed"):
        s.service.stage(s.identity, s.archive, preparation=service, owner=first)
    assert s.service.read(s.identity) is None
    s.service.stage(s.identity, s.archive, preparation=service, owner=second)
    assert s.service.read(s.identity)["commit"] == second["selected_commit"]


@pytest.mark.parametrize("field", ["owner_token", "lease_expires_at", "worker_authorized_until", "deadline_at", "selected_commit"])
def test_actual_source_transaction_fences_owner_and_all_lifetimes(staging, monkeypatch, field):
    s = staging
    _, _, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    owner, _ = service._claim(s.identity, arguments["deadline_at"])
    service.check(s.identity, owner, selected_commit=s.archive.commit_sha)
    original = s.service.repository._client.transact_write_items

    def raced(**kwargs):
        value = "c" * 40 if field == "selected_commit" else "changed-owner" if field == "owner_token" else "2000-01-01T00:00:00.000000Z"
        s.service.repository._client.update_item(
            TableName=s.service.repository.table_name,
            Key=_serialize({"event_id": owner["event_id"], "arrived_at": owner["arrived_at"]}),
            UpdateExpression="SET #field = :value",
            ExpressionAttributeNames={"#field": field},
            ExpressionAttributeValues=_serialize({":value": value}),
        )
        return original(**kwargs)

    monkeypatch.setattr(s.service.repository._client, "transact_write_items", raced)
    with pytest.raises(ClientError):
        s.service.stage(s.identity, s.archive, preparation=service, owner=owner)
    assert s.service.read(s.identity) is None


def test_owner_renewal_cannot_replace_fresh_worker_polls(staging, monkeypatch):
    s = staging
    now, _, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    owner, _ = service._claim(s.identity, arguments["deadline_at"])
    for elapsed in (10, 20, 40):
        now[0] = NOW + timedelta(seconds=elapsed)
        service.check(s.identity, owner, renew=True)
    now[0] = NOW + timedelta(seconds=46)
    with pytest.raises(TaskStoreError, match="lease expired"):
        service.check(s.identity, owner, renew=True)


def test_preparation_cannot_extend_fixed_deadline_or_stage_terminal_task(staging, monkeypatch):
    s = staging
    now, _, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    owner, _ = service._claim(s.identity, arguments["deadline_at"])
    service.check(s.identity, owner, selected_commit=s.archive.commit_sha)
    now[0] = arguments["deadline_at"]
    with pytest.raises(TaskStoreError, match="deadline elapsed"):
        service._claim(s.identity, now[0] + timedelta(minutes=10))
    now[0] = NOW
    original = s.s3.put_object

    def terminal(**kwargs):
        result = original(**kwargs)
        s.service.repository._client.update_item(
            TableName=s.service.repository.table_name,
            Key=_serialize({"event_id": task_partition(s.identity.task_id), "arrived_at": "META"}),
            UpdateExpression="SET #state = :failed",
            ExpressionAttributeNames={"#state": "state"},
            ExpressionAttributeValues=_serialize({":failed": "failed"}),
        )
        return result

    monkeypatch.setattr(s.s3, "put_object", terminal)
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="no longer authorizes"):
        s.service.stage(s.identity, s.archive, preparation=service, owner=owner)
    assert s.service.repository._get(task_ops_partition(s.identity.task_id), "SOURCE#" + owner["request_digest"]) is None


@pytest.mark.asyncio
async def test_poll_that_races_source_commit_returns_ready(staging, monkeypatch):
    s = staging
    _, _, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    original = service._claim

    def raced(identity, deadline_at):
        row, _ = original(identity, deadline_at)
        service.check(identity, row, selected_commit=s.archive.commit_sha)
        s.service.stage(identity, s.archive, preparation=service, owner=row)
        return original(identity, deadline_at)

    monkeypatch.setattr(service, "_claim", raced)
    assert await service.request(s.identity, **arguments) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_replica", [False, True])
async def test_uncertain_claim_reads_identical_winner_without_launching(staging, monkeypatch, other_replica):
    import uuid

    s = staging
    _, jobs, arguments = context(s, monkeypatch)
    service = TaskSourcePreparation(s.service, fetch=AsyncMock())
    original = s.service.repository._client.transact_write_items

    def response_lost(**kwargs):
        if other_replica:
            kwargs["TransactItems"][0]["Put"]["Item"]["owner_token"] = {"S": str(uuid.uuid4())}
        original(**kwargs)
        raise ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems")

    monkeypatch.setattr(s.service.repository._client, "transact_write_items", response_lost)
    pending = await service.request(s.identity, **arguments)
    assert pending["operation_status"] == "pending" and jobs == []
    stored = s.service.repository._get(task_ops_partition(s.identity.task_id), "SOURCE_PREPARATION#" + pending["operation_id"])
    assert pending["deadline_at"] == stored["deadline_at"]
