"""Slow provider work cannot replay effects or outlive its current authority."""

# ruff: noqa: F811 -- imported pytest fixtures
import asyncio
from contextlib import asynccontextmanager
from copy import copy, deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import ClientError

from src.agentauth.task_completion_service import KEY, PREPARATION_PREFIX, TaskCompletionService, completion_finalization_fence, operation_digest
from src.agentauth.task_publication_background import timestamp
from src.tasks.records import payload_digest, task_ops_partition
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_publication_service import publication  # noqa: F401
from tests.tasks.test_store import NOW, client  # noqa: F401
from tests.tasks.test_store import concurrent_store as store  # noqa: F401


class Launcher:
    def __init__(self):
        self.work = []

    def __call__(self, key, operation):
        self.work.append((key, operation))


@pytest.fixture
def background(publication):
    s = publication
    current = [NOW]
    s.service.clock = lambda: current[0]
    attempt = {
        "run": {key: getattr(s.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": s.identity.runtime_attempt_id,
    }
    launch = Launcher()
    return SimpleNamespace(
        s=s,
        current=current,
        launch=launch,
        parameters={"attempt": attempt, "deadline_at": NOW + timedelta(minutes=10), "launch": launch},
    )


@pytest.mark.asyncio
async def test_slow_publication_polls_across_service_instances_without_reexecution(background):
    b, s = background, background.s
    started, finish = asyncio.Event(), asyncio.Event()

    async def publish(**kwargs):
        started.set()
        await finish.wait()
        await kwargs["reauthorize"]()
        return s.result

    s.publisher.side_effect = publish
    pending = await s.service.request(s.identity, **b.parameters, **s.arguments)
    assert set(pending) == {
        "schema_version",
        "operation_status",
        "operation",
        "operation_id",
        "attempt",
        "repository_binding",
        "deadline_at",
        "retry_after_seconds",
    }
    assert pending["operation_status"] == "pending" and pending["operation"] == "repository-publication"
    s.publisher.assert_not_awaited()
    work = asyncio.create_task(b.launch.work[0][1]())
    await started.wait()
    second_gateway = copy(s.service)
    b.current[0] += timedelta(seconds=30)
    assert await second_gateway.request(s.identity, **{**b.parameters, "deadline_at": NOW + timedelta(hours=1)}, **s.arguments) == pending
    assert len(b.launch.work) == 1
    row = s.service.read(s.identity)
    assert row["worker_authorized_until"] == timestamp(NOW + timedelta(seconds=75))
    assert row["deadline_at"] == pending["deadline_at"]
    b.current[0] += timedelta(seconds=30)
    finish.set()
    await work
    confirmed = await second_gateway.request(s.identity, **b.parameters, **s.arguments)
    assert confirmed == {**s.result, "receipt_id": pending["operation_id"]}
    s.publisher.assert_awaited_once()


@pytest.mark.parametrize("failure", ["provider", "cancel", "deadline", "worker", "owner", "revoked"])
@pytest.mark.asyncio
async def test_failed_or_lost_publication_never_restarts(background, failure):
    b, s = background, background.s

    async def publish(**kwargs):
        if failure == "provider":
            raise TimeoutError("acknowledgement lost")
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure == "deadline":
            b.current[0] += timedelta(minutes=11)
        if failure == "worker":
            b.current[0] += timedelta(seconds=46)
        if failure == "owner":
            row = s.service.read(s.identity)
            s.service.repository._client.put_item(
                TableName=s.service.repository.table_name,
                Item=_serialize({**row, "owner_token": "different-owner"}),
            )
        if failure == "revoked":
            s.policy["allowed_tools"] = []
        await kwargs["reauthorize"]()
        return s.result

    s.publisher.side_effect = publish
    await s.service.request(s.identity, **b.parameters, **s.arguments)
    with pytest.raises((Exception, asyncio.CancelledError)):
        await b.launch.work[0][1]()
    assert s.service.read(s.identity)["operation_status"] != "confirmed"
    if failure == "owner":
        # The stale owner cannot mark a replacement owner's journal unknown.
        # An authorized poll may observe that journal, but cannot launch it.
        assert (await s.service.request(s.identity, **b.parameters, **s.arguments))["operation_status"] == "pending"
    else:
        with pytest.raises(Exception):
            await s.service.request(s.identity, **b.parameters, **s.arguments)
    assert len(b.launch.work) == 1
    s.publisher.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_loss_does_not_create_a_replacement_publisher(background):
    b, s = background, background.s
    await s.service.request(s.identity, **b.parameters, **s.arguments)
    # The owner disappeared before executing its closure; a different gateway
    # cannot know whether that owner had already sent a provider write.
    replacement = Launcher()
    b.current[0] += timedelta(seconds=50)
    await s.service.request(s.identity, **{**b.parameters, "launch": replacement}, **s.arguments)
    assert replacement.work == []
    b.current[0] += timedelta(minutes=10)
    with pytest.raises(TaskStoreError, match="deadline"):
        await s.service.request(s.identity, **{**b.parameters, "launch": replacement}, **s.arguments)
    s.publisher.assert_not_awaited()


def confirm_during_worker_refresh(repository, monkeypatch, result, *, observation_expiry=None):
    transact = repository._client.transact_write_items

    def race(**kwargs):
        update = kwargs["TransactItems"][0].get("Update")
        if update and update.get("UpdateExpression") == "SET worker_authorized_until = :until":
            from src.tasks.store import _deserialize

            key = _deserialize(update["Key"])
            row = repository._get(key["event_id"], key["arrived_at"])
            changed = {**row, "operation_status": "confirmed", "result": result}
            if observation_expiry is not None:
                changed["observation_expires_at"] = observation_expiry
            repository._client.put_item(TableName=repository.table_name, Item=_serialize(changed))
        return transact(**kwargs)

    monkeypatch.setattr(repository._client, "transact_write_items", race)


@pytest.mark.asyncio
async def test_publication_confirmation_racing_poll_returns_exact_committed_receipt(background, monkeypatch):
    b, s = background, background.s
    pending = await s.service.request(s.identity, **b.parameters, **s.arguments)
    confirm_during_worker_refresh(s.service.repository, monkeypatch, s.result)
    response = await s.service.request(s.identity, **b.parameters, **s.arguments)
    assert response == {**s.result, "receipt_id": pending["operation_id"]}
    assert len(b.launch.work) == 1


@pytest.mark.asyncio
async def test_publication_launch_refusal_and_mismatched_attempt_cannot_start(background):
    b, s = background, background.s
    wrong = deepcopy(b.parameters)
    wrong["attempt"]["runtime_attempt_id"] = "foreign"
    with pytest.raises(TaskStoreError, match="attempt"):
        await s.service.request(s.identity, **wrong, **s.arguments)
    assert s.service.read(s.identity) is None

    def refuse(*args):
        raise RuntimeError("shutting down")

    with pytest.raises(TaskStoreError, match="not launched"):
        await s.service.request(s.identity, **{**b.parameters, "launch": refuse}, **s.arguments)
    assert s.service.read(s.identity)["operation_status"] == "unknown"
    s.publisher.assert_not_awaited()


@pytest.fixture
async def observation(background, monkeypatch):
    b, s = background, background.s
    await s.service.execute(s.identity, **s.arguments)
    service = TaskCompletionService(s.service, observe=AsyncMock(return_value=s.result))
    # These tests exercise preparation fencing against real DynamoDB. Existing
    # completion tests cover detached acceptance mappings and provider drift.
    prepared = [s.service.read(s.identity), {"criterion": "approved-check"}, payload_digest([])]
    service.prepare = lambda identity: deepcopy(prepared)
    monkeypatch.setattr("src.agentauth.task_completion_service.completion_policy", lambda *args: "validated-change")
    return SimpleNamespace(b=b, s=s, service=service, prepared=prepared)


@pytest.mark.asyncio
async def test_completion_and_finalization_observe_separately_with_exact_receipts(observation):
    o, b = observation, observation.b
    first = await o.service.request(o.s.identity, **b.parameters)
    assert first["operation"] == "repository-completion"
    await b.launch.work[0][1]()
    completed = await o.service.request(o.s.identity, **b.parameters)
    assert completed["status"] == "verified"
    digest = "f" * 64
    second = await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest=digest)
    assert second["operation"] == "finalize" and second["operation_id"] != first["operation_id"]
    assert len(b.launch.work) == 2
    await b.launch.work[1][1]()
    assert await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest=digest) == completed
    o.service.observe.assert_awaited()
    assert o.service.observe.await_count == 2
    snapshot = o.s.service.repository.read_task(o.s.identity.task_id)
    fence = completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, digest, now=b.current[0])
    o.s.service.repository._client.transact_write_items(TransactItems=[fence])
    with pytest.raises(TaskStoreError, match="different finalization"):
        completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, "e" * 64, now=b.current[0])
    row = o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), KEY)
    o.s.service.repository._client.put_item(
        TableName=o.s.service.repository.table_name,
        Item=_serialize({**row, "observation_expires_at": timestamp(NOW - timedelta(seconds=1))}),
    )
    with pytest.raises(ClientError):
        o.s.service.repository._client.transact_write_items(TransactItems=[fence])


@pytest.mark.asyncio
async def test_legacy_finalization_records_exact_digest_with_the_same_freshness_fence(observation):
    o, b = observation, observation.b
    snapshot = o.s.service.repository.read_task(o.s.identity.task_id)
    digest = "f" * 64
    ordinary = await o.service.execute(o.s.identity)
    with pytest.raises(TaskStoreError, match="different finalization"):
        completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, digest, now=b.current[0])
    final = await o.service.execute(o.s.identity, operation="finalize", request_digest=digest)
    assert final == ordinary
    row = o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), KEY)
    assert row["finalization_request_digest"] == digest
    assert row["observation_expires_at"] == timestamp(b.current[0] + timedelta(seconds=15))
    fence = completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, digest, now=b.current[0])
    o.s.service.repository._client.transact_write_items(TransactItems=[fence])
    b.current[0] += timedelta(seconds=15)
    with pytest.raises(TaskStoreError, match="stale"):
        completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, digest, now=b.current[0])
    o.s.publisher.assert_awaited_once()
    assert o.service.observe.await_count == 2 and b.launch.work == []


@pytest.mark.parametrize("method", ["execute", "request"])
@pytest.mark.parametrize(
    "operation,digest",
    [
        ("unsupported", None),
        ("repository-completion", "f" * 64),
        ("finalize", None),
        ("finalize", "not-a-digest"),
    ],
)
@pytest.mark.asyncio
async def test_legacy_and_async_completion_reject_invalid_request_identity_before_observing(observation, method, operation, digest):
    o = observation
    arguments = {"operation": operation, "request_digest": digest}
    if method == "request":
        arguments.update(o.b.parameters)
    with pytest.raises(TaskStoreError, match="request identity"):
        await getattr(o.service, method)(o.s.identity, **arguments)
    o.service.observe.assert_not_awaited()
    assert o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), KEY) is None
    assert o.b.launch.work == []


@pytest.mark.asyncio
async def test_completion_confirmation_racing_poll_returns_exact_committed_receipt(observation, monkeypatch):
    o, b = observation, observation.b
    expected = await o.service.execute(o.s.identity)
    await o.service.request(o.s.identity, **b.parameters)
    confirm_during_worker_refresh(o.s.service.repository, monkeypatch, expected, observation_expiry=timestamp(NOW + timedelta(seconds=15)))
    response = await o.service.request(o.s.identity, **b.parameters)
    assert response == expected
    assert len(b.launch.work) == 1


@pytest.mark.parametrize("elapsed", [0, 16])
@pytest.mark.asyncio
async def test_report_repair_requires_new_observation_after_confirmed_operations(observation, elapsed):
    o, b = observation, observation.b
    first = await o.service.request(o.s.identity, **b.parameters)
    await b.launch.work[0][1]()
    verified = await o.service.request(o.s.identity, **b.parameters)
    # A report correction adds confirmed model/tool reads after completion was
    # observed. The same publication needs a NEW observation, not the old proof
    # or a permanently unverified result.
    b.current[0] += timedelta(seconds=elapsed)
    o.prepared[2] = "a" * 64
    pending = await o.service.request(o.s.identity, **b.parameters)
    assert pending["operation_status"] == "pending"
    assert pending["operation_id"] != first["operation_id"]
    assert pending["deadline_at"] == first["deadline_at"]
    assert len(b.launch.work) == 2
    assert await o.service.request(o.s.identity, **b.parameters) == pending
    assert len(b.launch.work) == 2
    request = {"identity": o.prepared[0]["binding"]["identity"], "operation": "repository-completion", "request_digest": None}
    row = o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), PREPARATION_PREFIX + payload_digest(request))
    assert row["observation_generation"] == 2
    assert row["observation_history"][0]["result"] == verified
    assert row["observation_history"][0]["binding"]["operations_digest"] == payload_digest([])
    await b.launch.work[1][1]()
    refreshed = await o.service.request(o.s.identity, **b.parameters)
    assert refreshed["status"] == "verified"
    assert refreshed["operations_digest"] == "a" * 64
    assert refreshed["receipt_id"] != verified["receipt_id"]
    assert o.service.observe.await_count == 2
    o.s.publisher.assert_awaited_once()


@pytest.mark.parametrize("state", ["pending", "failed"])
@pytest.mark.asyncio
async def test_report_repair_cannot_replace_unconfirmed_observation(observation, state):
    o, b = observation, observation.b
    await o.service.request(o.s.identity, **b.parameters)
    if state == "failed":
        o.service.observe.side_effect = RuntimeError("provider read unavailable")
        with pytest.raises(RuntimeError):
            await b.launch.work[0][1]()
    o.prepared[2] = "a" * 64
    with pytest.raises(TaskStoreError, match="evidence changed"):
        await o.service.request(o.s.identity, **b.parameters)
    assert len(b.launch.work) == 1


@pytest.mark.parametrize("changed", ["publication", "requirements"])
@pytest.mark.asyncio
async def test_report_repair_cannot_rebind_publication_or_acceptance(observation, changed):
    o, b = observation, observation.b
    await o.service.request(o.s.identity, **b.parameters)
    await b.launch.work[0][1]()
    if changed == "publication":
        o.prepared[0]["request_digest"] = "b" * 64
    else:
        o.prepared[1] = {"other-criterion": "approved-check"}
    o.prepared[2] = "a" * 64
    with pytest.raises(TaskStoreError, match="evidence changed"):
        await o.service.request(o.s.identity, **b.parameters)
    assert len(b.launch.work) == 1


@pytest.mark.asyncio
async def test_stale_confirmed_completion_is_not_a_fresh_finalization_check(observation):
    o, b = observation, observation.b
    await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest="f" * 64)
    await b.launch.work[0][1]()
    b.current[0] += timedelta(seconds=16)
    snapshot = o.s.service.repository.read_task(o.s.identity.task_id)
    with pytest.raises(TaskStoreError, match="stale"):
        completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, "f" * 64, now=b.current[0])
    fresh = await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest="f" * 64)
    assert fresh["operation_status"] == "pending"
    assert fresh["deadline_at"] == timestamp(b.parameters["deadline_at"])
    assert len(b.launch.work) == 2
    request = {"identity": o.prepared[0]["binding"]["identity"], "operation": "finalize", "request_digest": "f" * 64}
    preparation = o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), PREPARATION_PREFIX + payload_digest(request))
    assert preparation["observation_generation"] == 2
    assert preparation["observation_history"][0]["generation"] == 1
    assert preparation["observation_history"][0]["result"]["status"] == "verified"
    assert preparation["owner_token"] != preparation["observation_history"][0]["owner_token"]
    await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest="f" * 64)
    assert len(b.launch.work) == 2
    with pytest.raises(TaskStoreError, match="stale"):
        completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, "f" * 64, now=b.current[0])
    await b.launch.work[1][1]()
    assert (await o.service.request(o.s.identity, **b.parameters, operation="finalize", request_digest="f" * 64))["status"] == "verified"
    completion_finalization_fence(o.s.service.repository, o.s.identity, snapshot, "f" * 64, now=b.current[0])
    o.s.publisher.assert_awaited_once()
    assert o.service.observe.await_count == 2


@pytest.mark.asyncio
async def test_completion_observation_refresh_is_bounded_by_initial_deadline_and_count(observation, monkeypatch):
    o, b = observation, observation.b
    monkeypatch.setattr("src.agentauth.task_completion_service.MAX_OBSERVATIONS", 2)
    await o.service.request(o.s.identity, **b.parameters)
    await b.launch.work[0][1]()
    b.current[0] += timedelta(seconds=16)
    await o.service.request(o.s.identity, **b.parameters)
    await b.launch.work[1][1]()
    b.current[0] += timedelta(seconds=16)
    with pytest.raises(TaskStoreError, match="limit"):
        await o.service.request(o.s.identity, **b.parameters)
    assert len(b.launch.work) == 2
    b.current[0] = b.parameters["deadline_at"]
    with pytest.raises(TaskStoreError, match="deadline"):
        await o.service.request(o.s.identity, **{**b.parameters, "deadline_at": NOW + timedelta(hours=1)})
    assert len(b.launch.work) == 2
    o.s.publisher.assert_awaited_once()


@pytest.mark.parametrize("failure", ["drift", "evidence", "worker", "deadline"])
@pytest.mark.asyncio
async def test_changed_or_expired_completion_cannot_create_verified_receipt(observation, failure):
    o, b = observation, observation.b

    async def observe(**kwargs):
        if failure == "drift":
            return {**o.s.result, "provider_head": "0" * 40}
        if failure == "evidence":
            o.prepared[2] = "0" * 64
        if failure == "worker":
            b.current[0] += timedelta(seconds=46)
        if failure == "deadline":
            b.current[0] += timedelta(minutes=11)
        return o.s.result

    o.service.observe.side_effect = observe
    await o.service.request(o.s.identity, **b.parameters)
    with pytest.raises(TaskStoreError):
        await b.launch.work[0][1]()
    assert o.s.service.repository._get(task_ops_partition(o.s.identity.task_id), KEY) is None
    with pytest.raises(TaskStoreError):
        await o.service.request(o.s.identity, **b.parameters)
    assert len(b.launch.work) == 1


@pytest.mark.parametrize("asynchronous", [False, True], ids=["legacy-worker", "async-worker"])
@pytest.mark.asyncio
async def test_http_completion_and_finalize_wait_for_separate_fresh_provider_observations(observation, monkeypatch, asynchronous):
    from fastapi import FastAPI

    from src.agentauth import (
        task_background,
        task_completion_service,
        task_publication_service,
        task_repository_publication,
        task_runtime_routes,
        task_source_staging,
        task_tool_routes,
        task_validation_evidence,
    )
    from src.agentauth.routes import require_agent_transport
    from src.shared import database
    from src.tasks import command_routes, routes
    from tests.agentauth.test_task_publication_service import PERMISSIONS
    from tests.tasks.test_task_commands import final_body, model, turn

    o, b, s = observation, observation.b, observation.s
    repository = s.service.repository
    model(repository, s.identity, turn(repository, s.identity, 1))
    o.prepared[2] = operation_digest(repository, s.identity.task_id)
    monkeypatch.setattr(task_tool_routes, "authenticate_task_attempt", AsyncMock(return_value=s.identity))
    monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", AsyncMock(return_value=s.identity))
    monkeypatch.setattr(task_tool_routes, "TaskServicePolicyStore", lambda **kw: SimpleNamespace(get=lambda **kw: s.policy))
    import json

    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", json.dumps({s.policy["allowed_personas"][0]: list(PERMISSIONS)}))
    monkeypatch.setattr(task_tool_routes, "require_current_owner", AsyncMock())
    monkeypatch.setattr(routes, "get_store", lambda: s.artifacts)
    monkeypatch.setattr(command_routes, "get_store", lambda: s.artifacts)
    monkeypatch.setattr(command_routes, "settle_admission_headroom", AsyncMock())
    monkeypatch.setattr(task_source_staging, "TaskSourceStaging", lambda *a, **kw: s.service.staging)
    monkeypatch.setattr(task_validation_evidence, "TaskValidationEvidence", lambda *a, **kw: s.service.validations)
    proof = SimpleNamespace(deadline_at=b.parameters["deadline_at"], reauthorize=AsyncMock())
    monkeypatch.setattr(task_background.RequestProof, "capture", lambda *args: proof)
    publication_type = task_publication_service.TaskPublicationService
    monkeypatch.setattr(
        task_publication_service,
        "TaskPublicationService",
        lambda *args, **kw: publication_type(*args, **kw, clock=lambda: b.current[0]),
    )

    def completion(publication, **kwargs):
        service = TaskCompletionService(publication, **kwargs)
        service.prepare = o.service.prepare
        return service

    monkeypatch.setattr(task_completion_service, "TaskCompletionService", completion)
    sessions = []

    @asynccontextmanager
    async def session():
        sessions.append("opened")
        try:
            yield SimpleNamespace(expire_all=lambda: None)
        finally:
            sessions.append("closed")

    monkeypatch.setattr(database, "get_session_factory", lambda: session)
    permits = [asyncio.Event(), asyncio.Event()]
    if not asynchronous:
        for permit in permits:
            permit.set()
    observed = []

    async def observe(**kwargs):
        index = len(observed)
        observed.append(kwargs["receipt"])
        await permits[index].wait()
        await kwargs["reauthorize"]()
        return s.result

    monkeypatch.setattr(task_repository_publication, "observe_task_change", observe)
    app = FastAPI()
    app.dependency_overrides[require_agent_transport] = lambda: None
    app.dependency_overrides[database.get_db] = lambda: None
    app.include_router(task_tool_routes.router)
    app.include_router(command_routes.router)

    async def poll(http, route, body):
        for _ in range(100):
            response = await http.post(route, json=body)
            if response.status_code != 202:
                return response
            await asyncio.sleep(0.01)
        pytest.fail("Provider receipt did not become available")

    try:
        headers = {task_background.PROVIDER_PROTOCOL_HEADER: task_background.PROVIDER_PROTOCOL} if asynchronous else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway", headers=headers) as http:
            completion_body = {"schema_version": "1.0", "attempt": b.parameters["attempt"]}
            response = await http.post("/internal/v1/agent/task/repository-completion", json=completion_body)
            if asynchronous:
                assert response.status_code == 202, response.text
                assert response.json()["operation"] == "repository-completion"
                permits[0].set()
                response = await poll(http, "/internal/v1/agent/task/repository-completion", completion_body)
            assert response.status_code == 200 and response.json()["status"] == "verified", response.text
            final = final_body(s.identity)
            response = await http.post("/internal/v1/agent/task/finalize", json=final)
            if asynchronous:
                assert response.status_code == 202, response.text
                assert response.json()["operation"] == "finalize"
                assert repository.read_task(s.identity.task_id)["state"] != "completed"
                permits[1].set()
                response = await poll(http, "/internal/v1/agent/task/finalize", final)
            assert response.status_code == 200 and response.json()["status"] == "completed", response.text
            assert repository.read_task(s.identity.task_id)["state"] == "completed"
            row = repository._get(task_ops_partition(s.identity.task_id), KEY)
            assert row["finalization_request_digest"] == payload_digest(final)
            assert row["observation_expires_at"] == timestamp(b.current[0] + timedelta(seconds=15))
            repeated = await http.post("/internal/v1/agent/task/finalize", json=final)
            assert repeated.json() == response.json()
        assert len(observed) == 2 and sessions == ["opened", "closed", "opened", "closed"]
        s.publisher.assert_awaited_once()
    finally:
        await task_background.drain(app)
