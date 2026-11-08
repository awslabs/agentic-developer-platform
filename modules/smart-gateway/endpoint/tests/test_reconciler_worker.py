"""Smart Endpoint worker tests against a local operation store and fake Kubernetes client."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reconciler.worker import scan_once
from reconciler import worker
from reconciler.fencing import claim, renew, maintained_lease
from src.shared.models.base import Base
from src.shared.models.smart_endpoint import SmartEndpointEvent, SmartEndpointOperation


@pytest_asyncio.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'operations.db'}")
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE users (id VARCHAR(255) PRIMARY KEY)"))
        await connection.execute(text("INSERT INTO users (id) VALUES ('admin')"))
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[SmartEndpointOperation.__table__, SmartEndpointEvent.__table__])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


class DeploymentClient:
    def __init__(self):
        self.patches = []
        self.replicas = 0
        self.version = 1
        self.lock = threading.Lock()

    def patch_namespaced_deployment(self, name, namespace, body, *, _request_timeout):
        with self.lock:
            if body["metadata"]["resourceVersion"] != str(self.version):
                raise RuntimeError("409 Conflict")
            assert body["metadata"]["annotations"]["smart-endpoint.adp/claim"]
            self.version += 1
            return SimpleNamespace(metadata=SimpleNamespace(resource_version=str(self.version)))

    def patch_namespaced_deployment_scale(self, name, namespace, body, *, _request_timeout):
        assert all(value > 0 for value in _request_timeout)
        with self.lock:
            if body["metadata"]["resourceVersion"] != str(self.version):
                raise RuntimeError("409 Conflict")
            self.patches.append((name, namespace, body))
            if self.replicas != body["spec"]["replicas"]:
                self.version += 1
            self.replicas = body["spec"]["replicas"]

    def read_namespaced_deployment(self, name, namespace, *, _request_timeout):
        assert (name, namespace) == ("von", "smart-gateway")
        assert all(value > 0 for value in _request_timeout)
        with self.lock:
            return SimpleNamespace(metadata=SimpleNamespace(resource_version=str(self.version)),
                                   spec=SimpleNamespace(replicas=self.replicas),
                                   status=SimpleNamespace(ready_replicas=self.replicas))


@pytest.mark.asyncio
async def test_enable_then_disable_records_success_and_events(database):
    client = DeploymentClient()
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="enable", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    assert await scan_once(database, client, "worker") is True
    async with database() as db:
        enable = (await db.scalars(select(SmartEndpointOperation))).one()
        assert enable.status == "succeeded"
        assert enable.progress == "ready"
        assert enable.completed_at is not None
        assert enable.retries == 1
        assert enable.lease_owner is None
        db.add(SmartEndpointOperation(action="disable", idempotency_key="disable", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    assert await scan_once(database, client, "worker") is True
    assert await scan_once(database, client, "worker") is False
    assert client.patches == [
        ("von", "smart-gateway", {"metadata": {"resourceVersion": "2"}, "spec": {"replicas": 1}}),
        ("von", "smart-gateway", {"metadata": {"resourceVersion": "4"}, "spec": {"replicas": 0}}),
    ]
    async with database() as db:
        operations = (await db.scalars(select(SmartEndpointOperation))).all()
        assert all(operation.status == "succeeded" and operation.completed_at for operation in operations)
        events = (await db.scalars(select(SmartEndpointEvent))).all()
        assert {event.event_type for event in events} == {"scaled_up", "scaled_down"}
        assert {event.operation_id for event in events} == {operation.id for operation in operations}


class ControllerWritesAfterClaim(DeploymentClient):
    """The Deployment controller bumps the resourceVersion right after the claim patch (EKS Auto Mode)."""

    def __init__(self, *, steal_claim=False):
        super().__init__()
        self.annotations = {}
        self.steal_claim = steal_claim
        self.conflicts = 0

    def patch_namespaced_deployment(self, name, namespace, body, *, _request_timeout):
        result = super().patch_namespaced_deployment(name, namespace, body, _request_timeout=_request_timeout)
        with self.lock:
            self.annotations["smart-endpoint.adp/claim"] = body["metadata"]["annotations"]["smart-endpoint.adp/claim"]
            self.version += 1  # status write by the controller, invisible to the caller
            if self.steal_claim:
                self.annotations["smart-endpoint.adp/claim"] = "another-worker:9"
        return result

    def patch_namespaced_deployment_scale(self, name, namespace, body, *, _request_timeout):
        with self.lock:
            if body["metadata"]["resourceVersion"] != str(self.version):
                self.conflicts += 1
        return super().patch_namespaced_deployment_scale(name, namespace, body, _request_timeout=_request_timeout)

    def read_namespaced_deployment(self, name, namespace, *, _request_timeout):
        result = super().read_namespaced_deployment(name, namespace, _request_timeout=_request_timeout)
        result.metadata.annotations = dict(self.annotations)
        return result


@pytest.mark.asyncio
async def test_scale_retries_a_conflict_after_the_claim_when_the_claim_is_still_ours(database):
    """#9707: the 2026-11-07 dev deployment failed every operation with 409 on the scale patch."""
    client = ControllerWritesAfterClaim()
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", status="pending", idempotency_key="k1", request_digest="d1", actor_user_id="admin"))
        await db.commit()
    await worker.scan_once(database, client, "worker-a")
    async with database() as db:
        operation = (await db.execute(select(SmartEndpointOperation))).scalars().one()
    assert client.conflicts == 1 and client.replicas == 1
    assert operation.status == "succeeded" and operation.error_class is None


@pytest.mark.asyncio
async def test_scale_conflict_does_not_retry_when_another_worker_took_the_claim(database):
    client = ControllerWritesAfterClaim(steal_claim=True)
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", status="pending", idempotency_key="k2", request_digest="d2", actor_user_id="admin"))
        await db.commit()
    await worker.scan_once(database, client, "worker-a")
    async with database() as db:
        operation = (await db.execute(select(SmartEndpointOperation))).scalars().one()
    assert client.replicas == 0 and client.patches == []
    assert operation.status in {"unknown", "pending"} and operation.error_class == "RuntimeError"


@pytest.mark.asyncio
async def test_scale_failure_retries_then_exhausts_recovery(database):
    class FailingClient(DeploymentClient):
        def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
            raise OSError("API unavailable")

    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="retry", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    for attempt in range(1, 4):
        assert await scan_once(database, FailingClient(), "worker") is True
        async with database() as db:
            operation = (await db.scalars(select(SmartEndpointOperation))).one()
            assert operation.retries == attempt
            assert operation.status == ("failed" if attempt == 3 else "unknown")
            assert operation.error_class == "OSError"
            assert operation.lease_owner is None
            assert (operation.completed_at is not None) == (attempt == 3)
    assert await scan_once(database, FailingClient(), "worker") is False
    async with database() as db:
        events = (await db.scalars(select(SmartEndpointEvent))).all()
        assert [event.event_type for event in events] == ["recovery_exhausted"]


@pytest.mark.asyncio
async def test_successful_retry_clears_previous_error(database):
    class FailingClient(DeploymentClient):
        def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
            raise OSError("API unavailable")

    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="recover", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    await scan_once(database, FailingClient(), "first")
    await scan_once(database, DeploymentClient(), "second")
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "succeeded"
        assert operation.retries == 2
        assert operation.error_class is None
        assert [event.event_type for event in (await db.scalars(select(SmartEndpointEvent))).all()] == ["scaled_up"]


@pytest.mark.asyncio
async def test_interrupted_scale_expires_without_success_and_retries(database, monkeypatch):
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="interrupted", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    async def interrupted(client, replicas, progress):
        raise asyncio.CancelledError

    with monkeypatch.context() as patcher:
        patcher.setattr(worker, "scale_and_wait", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await scan_once(database, DeploymentClient(), "dead-worker")

    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "pending"
        assert operation.lease_owner == "dead-worker"
        assert operation.completed_at is None
        assert await db.scalar(select(SmartEndpointEvent.id)) is None
        await db.execute(update(SmartEndpointOperation).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()

    assert await scan_once(database, DeploymentClient(), "replacement") is True
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.retries == 2
        assert operation.status == "succeeded"


@pytest.mark.asyncio
async def test_lease_renewal_rejects_stale_owner_and_generation(database):
    async with database() as db:
        operation = SmartEndpointOperation(action="enable", idempotency_key="lease", request_digest="digest", actor_user_id="admin")
        db.add(operation)
        await db.commit()
        operation_id = operation.id

    generation = await claim(database, operation_id, "first")
    assert generation == 1
    assert await claim(database, operation_id, "second") is None
    assert await renew(database, operation_id, "second", generation) is False
    assert await renew(database, operation_id, "first", generation) is True
    async with database() as db:
        await db.execute(update(SmartEndpointOperation).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
    assert await renew(database, operation_id, "first", generation) is False
    assert await claim(database, operation_id, "second") == 2
    assert await renew(database, operation_id, "first", generation) is False


@pytest.mark.asyncio
async def test_two_workers_only_one_scales_the_operation(database, monkeypatch):
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="race", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    entered = asyncio.Event()
    release = asyncio.Event()
    actions = []

    async def scale_once(client, replicas, progress):
        actions.append(replicas)
        entered.set()
        await release.wait()
        await progress("ready 1/1")

    monkeypatch.setattr(worker, "scale_and_wait", scale_once)
    first = asyncio.create_task(scan_once(database, DeploymentClient(), "first"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        assert await scan_once(database, DeploymentClient(), "second") is False
    finally:
        release.set()
        await first

    assert actions == [1]
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "succeeded"
        assert operation.retries == 1
        events = (await db.scalars(select(SmartEndpointEvent))).all()
        assert [event.event_type for event in events] == ["scaled_up"]


@pytest.mark.asyncio
async def test_expired_worker_cannot_overwrite_replacement_result(database, monkeypatch):
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="stale", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_first(client, replicas, progress):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        await progress("ready 1/1")

    monkeypatch.setattr(worker, "scale_and_wait", slow_first)
    first = asyncio.create_task(scan_once(database, DeploymentClient(), "first"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        async with database() as db:
            await db.execute(update(SmartEndpointOperation).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
            await db.commit()
        assert await scan_once(database, DeploymentClient(), "replacement") is True
    finally:
        release.set()
        assert await first is True

    assert calls == 2
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "succeeded"
        assert operation.retries == 2
        events = (await db.scalars(select(SmartEndpointEvent))).all()
        assert [event.event_type for event in events] == ["scaled_up"]


@pytest.mark.asyncio
async def test_readiness_timeout_records_progress_and_retries(database, monkeypatch):
    class NotReadyClient(DeploymentClient):
        def read_namespaced_deployment(self, name, namespace, **kwargs):
            deployment = super().read_namespaced_deployment(name, namespace, **kwargs)
            deployment.status.ready_replicas = 0
            return deployment

    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="timeout", request_digest="digest", actor_user_id="admin"))
        await db.commit()

    original = worker.scale_and_wait

    async def timed_out(client, replicas, progress):
        await original(client, replicas, progress, timeout=0.5, poll_interval=1)

    monkeypatch.setattr(worker, "scale_and_wait", timed_out)
    assert await scan_once(database, NotReadyClient(), "worker") is True
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "unknown"
        assert operation.progress == "ready 0/1"
        assert operation.error_class == "TimeoutError"
        assert operation.completed_at is None


@pytest.mark.asyncio
async def test_expired_third_claim_exhausts_without_a_fourth_scale(database):
    async with database() as db:
        operation = SmartEndpointOperation(action="enable", idempotency_key="exhausted", request_digest="digest", actor_user_id="admin")
        db.add(operation)
        await db.commit()
        operation_id = operation.id

    for generation in range(1, 4):
        assert await claim(database, operation_id, "interrupted") == generation
        async with database() as db:
            await db.execute(update(SmartEndpointOperation).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
            await db.commit()

    client = DeploymentClient()
    assert await scan_once(database, client, "replacement") is True
    assert client.patches == []
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        assert operation.status == "failed"
        assert operation.retries == 3
        assert operation.completed_at is not None
        events = (await db.scalars(select(SmartEndpointEvent))).all()
        assert [event.event_type for event in events] == ["recovery_exhausted"]


@pytest.mark.asyncio
async def test_serve_creates_client_on_first_tick_and_refreshes(monkeypatch):
    clock = [0]
    clients = []
    ticks = []

    async def scan(session_factory, client, worker_id):
        ticks.append(client)

    async def sleep(interval):
        assert interval == 10
        clock[0] += 1201
        if len(ticks) == 3:
            raise asyncio.CancelledError

    def client_factory():
        client = object()
        clients.append(client)
        return client

    monkeypatch.setattr(worker, "scan_once", scan)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    with pytest.raises(asyncio.CancelledError):
        await worker.serve(None, client_factory)
    assert ticks == [clients[0], clients[0], clients[1]]


@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [False, True])
async def test_delayed_scale_is_rejected_after_reclaim_enable_and_disable(database, exhausted):
    entered = threading.Event()
    release = threading.Event()
    rejected = threading.Event()

    class DelayedClient(DeploymentClient):
        def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
                try:
                    return super().patch_namespaced_deployment_scale(name, namespace, body, **kwargs)
                except RuntimeError:
                    rejected.set()
                    raise
            return super().patch_namespaced_deployment_scale(name, namespace, body, **kwargs)

    client = DelayedClient()
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="delayed", request_digest="digest", actor_user_id="admin",
                                     retries=2 if exhausted else 0))
        await db.commit()
    first = asyncio.create_task(scan_once(database, client, "first"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        async with database() as db:
            await db.execute(update(SmartEndpointOperation).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
            await db.commit()
        assert await scan_once(database, client, "replacement")
        async with database() as db:
            db.add(SmartEndpointOperation(action="disable", idempotency_key="disable", request_digest="digest", actor_user_id="admin"))
            await db.commit()
        assert await scan_once(database, client, "replacement")
        assert client.replicas == 0
    finally:
        release.set()
        await asyncio.wait_for(first, 2)
    assert rejected.is_set()
    assert client.replicas == 0
    async with database() as db:
        operations = (await db.scalars(select(SmartEndpointOperation))).all()
        assert [operation.status for operation in operations] == ["failed" if exhausted else "succeeded", "succeeded"]
        assert len((await db.scalars(select(SmartEndpointEvent))).all()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_method", ["patch_namespaced_deployment_scale", "read_namespaced_deployment"])
async def test_blocked_request_expires_without_recording_success(database, monkeypatch, blocked_method):
    entered = threading.Event()
    release = threading.Event()
    client = DeploymentClient()
    original_method = getattr(client, blocked_method)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_method(*args, **kwargs)

    monkeypatch.setattr(client, blocked_method, blocked)
    original_scale = worker.scale_and_wait

    async def bounded(*args):
        return await original_scale(*args, timeout=0.2)

    monkeypatch.setattr(worker, "scale_and_wait", bounded)
    async with database() as db:
        db.add(SmartEndpointOperation(action="enable", idempotency_key="blocked", request_digest="digest", actor_user_id="admin"))
        await db.commit()
    task = asyncio.create_task(scan_once(database, client, "worker"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert await asyncio.wait_for(task, 1)
        async with database() as db:
            operation = (await db.scalars(select(SmartEndpointOperation))).one()
            assert operation.status == "unknown"
            assert operation.error_class == "TimeoutError"
            assert operation.lease_owner is None
            assert operation.completed_at is None
            assert await db.scalar(select(SmartEndpointEvent.id)) is None
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_lease_loss_stops_the_action(monkeypatch):
    from reconciler import fencing

    stopped = asyncio.Event()

    async def lost(*args, **kwargs):
        return False

    async def action():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(fencing, "renew", lost)
    async with maintained_lease(None, "operation", "worker", 1, lease_seconds=0.03) as leased:
        with pytest.raises(RuntimeError, match="lease lost"):
            await asyncio.wait_for(leased(action()), 1)
    assert stopped.is_set()
