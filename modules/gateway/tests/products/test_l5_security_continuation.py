"""Durable handoff and recovery use real PostgreSQL transactions and leases."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from l5_services import security_remediation
from l5_services.api.results import create_results_router
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from sqlalchemy import ForeignKeyConstraint, MetaData, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_continuation as flow
from src.l5_continuation_context import ContinuationScope, aware, capture_context, capture_reference, context, fence
from src.products.models import Product, ProductOperation, Project
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

TASK = "tsk_00000000-0000-4000-8000-000000000001"
HEAD = "b" * 40
KEY = ("tenant", "result", "patch")


@pytest.fixture
async def continuation(pg_url, monkeypatch):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (Product, Project, SecurityRemediation, SecurityRemediationAttempt, ProductOperation):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor = flow.ContinuationSubject(user_id="owner", org_id="tenant", team_id="team")
    original = SimpleNamespace(
        tenant_id="tenant",
        product_id="product",
        project_id="project",
        run_id="original",
        configuration_id="configuration",
        admission={"scope": {"owner_id": "owner"}},
    )
    observation = {"state": "running"}
    owner = AsyncMock(return_value=(SimpleNamespace(configuration_id="configuration"), None))
    monkeypatch.setattr("src.auth.l5_owner_delegation._owner", owner)
    # Load and patch the backend's imported alias before patching its source.
    # Otherwise run() can first import it under this mock and leak the mocked
    # publisher into later tests after monkeypatch restores only the source.
    monkeypatch.setattr("src.l5_integration.service_publisher", lambda _: AsyncMock())
    monkeypatch.setattr("src.l5_queue_registry.publisher", lambda _: AsyncMock())
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=(None, original, None)))

    class Backend:
        def __init__(self, db, subject=actor, **_):
            self.db, self.actor = db, subject

        async def result_store(self, *_, **__):
            async def handoff(run, result, artifact, receipt, **kw):
                return await flow.enqueue(self, run, result, artifact, receipt, **kw)

            async def decorate(run, result, artifact, receipt, **kw):
                return await flow.decorate(self, run, result, artifact, receipt, **kw)

            return SimpleNamespace(
                session=self.db,
                actor_id=self.actor.user_id,
                clock=lambda: datetime.now(UTC),
                security_remediation_task=AsyncMock(side_effect=lambda *_: deepcopy(observation)),
                security_remediation_ci=AsyncMock(return_value={"head_revision": HEAD, "state": "passed", "reason_codes": []}),
                security_remediation_handoff=handoff,
                security_remediation_continuation=decorate,
            )

    async with sessions() as db:
        db.add(
            Product(
                tenant_id="tenant",
                id="product",
                name="Example",
                purpose="Offline continuation test",
                intended_users=[],
                owner_user_id="owner",
                team_id="team",
                starting_point="existing",
                created_by="owner",
            )
        )
        db.add(Project(tenant_id="tenant", id="project", name="Example", owner_user_id="owner"))
        db.add(
            SecurityRemediation(
                tenant_id=KEY[0],
                result_id=KEY[1],
                artifact_id=KEY[2],
                actor_id="owner",
                receipt={"state": "ready", "task_request": {"inputs": {"board": "frozen"}}, "auto_rescan": False, "delivery_mode": "pull_request"},
                updated_at=datetime.now(UTC),
            )
        )
        await db.commit()

    async def handoff():
        async with sessions() as db:
            return await security_remediation.inspect(await Backend(db).result_store(), "result", "patch", task_id=TASK, continue_work=True)

    async def read():
        async with sessions() as db:
            row = await db.get(SecurityRemediation, KEY)
            jobs = list((await db.scalars(select(ProductOperation).where(ProductOperation.operation == flow.OPERATION))).all())
            return row, jobs

    async def due():
        async with sessions() as db:
            await db.execute(update(ProductOperation).where(ProductOperation.operation == flow.OPERATION).values(retry_at=datetime.now(UTC)))
            await db.commit()

    async def change_receipt(**changes):
        async with sessions() as db:
            row = await db.get(SecurityRemediation, KEY)
            row.receipt = {**row.receipt, **changes}
            await db.commit()

    yield SimpleNamespace(
        sessions=sessions,
        Backend=Backend,
        actor=actor,
        original=original,
        observation=observation,
        handoff=handoff,
        read=read,
        due=due,
        change_receipt=change_receipt,
        owner=owner,
    )
    await engine.dispose()


async def test_task_binding_and_intent_commit_atomically_and_replay_never_renews(continuation):
    h = continuation
    async with h.sessions() as db:
        backend = h.Backend(db)
        row = await db.get(SecurityRemediation, KEY, with_for_update=True)
        receipt = {**row.receipt, "task_id": TASK}
        receipt["continuation"] = await flow.enqueue(backend, h.original, "result", "patch", receipt)
        row.receipt = receipt
        await db.rollback()
    row, jobs = await h.read()
    assert "task_id" not in row.receipt and jobs == []
    first = await h.handoff()
    row, jobs = await h.read()
    assert row.receipt["task_id"] == TASK and len(jobs) == 1
    initial = jobs[0]
    assert set(initial.request["subject"]) == set(flow.ContinuationSubject.model_fields)
    assert initial.request["subject"]["is_admin"] is False
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(state="blocked", receipt={"stage": "waiting_task", "reason_code": "owner_stop"}))
        await db.commit()
    replay = await h.handoff()
    _, jobs = await h.read()
    assert len(jobs) == 1 and jobs[0].expires_at == initial.expires_at
    assert first["continuation"]["operation_id"] == replay["continuation"]["operation_id"]
    assert replay["continuation"]["state"] == "blocked" and replay["continuation"]["reason_code"] == "owner_stop"
    assert await flow.claim(h.sessions) is None


async def test_get_does_not_adopt_legacy_task(continuation):
    h = continuation
    await h.change_receipt(task_id=TASK)
    async with h.sessions() as db:
        receipt = await security_remediation.inspect(await h.Backend(db).result_store(), "result", "patch", refresh=True, persist=False)
    assert "continuation" not in receipt
    assert (await h.read())[1] == []


@pytest.mark.parametrize(
    "ci,merge,expected",
    [
        ("pending", "waiting", ("waiting", "waiting_ci", None)),
        ("blocked", "blocked", ("blocked", "waiting_ci", None)),
        ("passed", "merged", ("complete", "complete", None)),
    ],
)
async def test_same_task_delivery_reports_ci_and_merge_without_opted_out_scan(continuation, monkeypatch, ci, merge, expected):
    h = continuation
    receipt = {"task_observation": {"validated_commit": HEAD}, "delivery_mode": "auto_merge", "auto_rescan": False}
    monkeypatch.setattr(flow, "fence", AsyncMock())
    monkeypatch.setattr(security_remediation, "inspect", AsyncMock(return_value=receipt))
    merged = {**receipt, "ci": {"state": ci}, "merge": {"state": merge}}
    monkeypatch.setattr("src.l5_security_remediation_merge.start", AsyncMock(return_value=merged))
    rescan = AsyncMock()
    monkeypatch.setattr("src.l5_security_remediation_rescan.start", rescan)
    job = SimpleNamespace(
        request={"result_id": "result", "artifact_id": "patch"},
        product_id="product",
        project_id="project",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    async with h.sessions() as db:
        assert await flow.advance(h.Backend(db), job) == expected
    rescan.assert_not_awaited()


@pytest.mark.parametrize(
    "ci,expected",
    [
        ({"state": "passed", "head_revision": HEAD}, ("complete", "complete", None)),
        ({"state": "pending", "head_revision": HEAD}, ("waiting", "waiting_ci", None)),
        ({"state": "blocked", "head_revision": HEAD, "reason_codes": ["failing_checks"]}, ("waiting", "waiting_ci", "failing_checks")),
        ({"state": "passed", "head_revision": "c" * 40}, ("blocked", "waiting_ci", "remediation_ci_unconfirmed")),
        (None, ("blocked", "waiting_ci", "remediation_ci_unconfirmed")),
    ],
)
async def test_pr_only_continuation_waits_for_current_head_ci_without_merge_or_scan(continuation, monkeypatch, ci, expected):
    h = continuation
    receipt = {
        "task_observation": {"validated_commit": HEAD},
        "delivery_mode": "pull_request",
        "publication": {"head_revision": HEAD},
        "ci": ci,
        "auto_rescan": False,
    }
    monkeypatch.setattr(flow, "fence", AsyncMock())
    monkeypatch.setattr(security_remediation, "inspect", AsyncMock(return_value=receipt))
    merge, rescan = AsyncMock(), AsyncMock()
    monkeypatch.setattr("src.l5_security_remediation_merge.start", merge)
    monkeypatch.setattr("src.l5_security_remediation_rescan.start", rescan)
    job = SimpleNamespace(
        request={"result_id": "result", "artifact_id": "patch"},
        product_id="product",
        project_id="project",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    async with h.sessions() as db:
        assert await flow.advance(h.Backend(db), job) == expected
    merge.assert_not_awaited()
    rescan.assert_not_awaited()


async def test_failed_task_readback_rolls_back_binding_and_enqueued_job(continuation):
    h = continuation
    async with h.sessions() as db:
        store = await h.Backend(db).result_store()
        store.security_remediation_task = AsyncMock(side_effect=HTTPException(404, detail={"code": "not_found"}))
        with pytest.raises(HTTPException):
            await security_remediation.inspect(store, "result", "patch", task_id=TASK, continue_work=True)
    row, jobs = await h.read()
    assert "task_id" not in row.receipt and jobs == []


async def test_product_archive_can_stop_worker_without_operation_product_lock_inversion(continuation):
    h = continuation
    await h.handoff()
    identity = await flow.claim(h.sessions)
    _, jobs = await h.read()
    job = jobs[0]
    scope = ContinuationScope(job.tenant_id, job.id, job.request_hash, aware(job.expires_at), lease_owner=identity[2])
    async with h.sessions() as archive, h.sessions() as worker_db:
        archive_pid = await archive.scalar(text("SELECT pg_backend_pid()"))
        worker_pid = await worker_db.scalar(text("SELECT pg_backend_pid()"))
        await archive.execute(update(Product).values(archived_at=datetime.now(UTC)))

        async def effect():
            with context(scope), pytest.raises(HTTPException):
                await fence(worker_db)

        worker = asyncio.create_task(effect())
        try:
            async with asyncio.timeout(10):
                async with h.sessions() as observer:
                    while archive_pid not in await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": worker_pid}):
                        assert not worker.done()
                        await asyncio.sleep(0.01)
                # This is the exact order used by the native archive operation.
                # If the worker took its lease row first, both transactions would
                # block each other here and PostgreSQL would abort the archive.
                await archive.execute(update(ProductOperation).where(ProductOperation.state == "running").values(state="cancelled"))
                await archive.commit()
                await worker
        finally:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    row, jobs = await h.read()
    assert jobs[0].state == "cancelled" and flow.status(jobs[0])["state"] == "blocked"
    assert row.receipt["task_id"] == TASK and await flow.claim(h.sessions) is None


async def test_twelve_competing_replicas_get_one_lease_and_stale_worker_cannot_finish(continuation):
    h = continuation
    await h.handoff()
    claims = await asyncio.gather(*(flow.claim(h.sessions) for _ in range(12)))
    winner = [identity for identity in claims if identity]
    assert len(winner) == 1
    old = winner[0]
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
    new = await flow.claim(h.sessions)
    assert new[:2] == old[:2] and new[2] != old[2]
    async with h.sessions() as db:
        assert await flow.finish(db, old, state="complete", stage="complete") is False
    _, jobs = await h.read()
    assert jobs[0].lease_owner == new[2] and jobs[0].callback_sequence == 2


@pytest.mark.parametrize(
    "stage,effect,expected",
    [
        ("waiting_task", {}, "blocked"),
        ("waiting_validation", {}, "blocked"),
        ("waiting_scan", {"rescan_workflow": {"run_input": {"commit": HEAD}}}, "unknown"),
        ("waiting_merge", {"merge_workflow": {"attempted": True}}, "unknown"),
    ],
)
async def test_deadline_crossing_between_observation_and_finish_stops_without_losing_unknown(continuation, monkeypatch, stage, effect, expected):
    h = continuation
    await h.handoff()
    await h.change_receipt(**effect)
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(expires_at=deadline))
        await db.commit()
    identity = await flow.claim(h.sessions)

    class AfterDeadline(datetime):
        @classmethod
        def now(cls, tz=None):
            return deadline + timedelta(seconds=1)

    async def driver(*_):
        monkeypatch.setattr(flow, "datetime", AfterDeadline)
        return "waiting", stage, None

    await flow.run(h.sessions, identity, driver=driver, backend_factory=h.Backend)
    _, jobs = await h.read()
    assert jobs[0].state == expected and jobs[0].retry_at is None
    assert jobs[0].receipt == {"stage": stage, "reason_code": "remediation_continuation_expired"}
    assert await flow.claim(h.sessions) is None


async def test_client_disconnect_after_handoff_does_not_own_delivery(continuation):
    """Real API route plus simulated ASGI transport disconnect; a fresh worker
    session progresses after the response client and request session are gone.
    """
    h = continuation

    async def backend():
        async with h.sessions() as db:
            yield h.Backend(db)

    app = FastAPI()
    app.include_router(create_results_router(backend), prefix="/v1/products/{product_id}/projects/{project_id}/l5/{service_id}")
    messages = []
    disconnected = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.start":
            messages.append(message)
            disconnected.set()
            raise ConnectionResetError("browser left after committed handoff")

    request = httpx.Request(
        "POST", "http://test/v1/products/product/projects/project/l5/security/results/result/continuum-patches/patch/verify", json={"task_id": TASK}
    )
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": request.content, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": request.url.path,
        "raw_path": request.url.raw_path,
        "query_string": b"",
        "root_path": "",
        "headers": [(key.lower(), value) for key, value in request.headers.raw],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    with pytest.raises(ConnectionResetError):
        await app(scope, receive, send)
    assert messages[0]["status"] == 200
    row, jobs = await h.read()
    assert row.receipt["task_id"] == TASK and len(jobs) == 1
    # No more client requests. Observation now comes from Task API authority.
    h.observation.update(state="completed", validated_commit=HEAD, publication={"number": 12, "head_revision": HEAD})
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    row, jobs = await h.read()
    assert jobs[0].state == "complete" and row.receipt["state"] == "pr_ready_unverified"
    assert row.receipt["fixed"] is False


@pytest.mark.parametrize("change", ["lease", "intent", "pointer", "deadline", "owner"])
async def test_effect_fence_refuses_changed_continuation(continuation, change):
    h = continuation
    await h.handoff()
    identity = await flow.claim(h.sessions)
    _, jobs = await h.read()
    saved = jobs[0]
    scope = ContinuationScope(saved.tenant_id, saved.id, saved.request_hash, aware(saved.expires_at), lease_owner=identity[2])
    async with h.sessions() as db:
        if change in {"lease", "deadline", "owner"}:
            values = (
                {"lease_owner": "another-worker"}
                if change == "lease"
                else {"actor_id": "another-owner"}
                if change == "owner"
                else {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
            await db.execute(update(ProductOperation).values(**values))
        else:
            row = await db.get(SecurityRemediation, KEY)
            row.receipt = {**row.receipt, **({"auto_rescan": True} if change == "intent" else {"continuation": None})}
        await db.commit()
    async with h.sessions() as db:
        with context(scope), pytest.raises(HTTPException):
            await fence(db)


async def test_expired_task_wait_stops_without_new_authorization(continuation):
    h = continuation
    await h.handoff()
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    _, jobs = await h.read()
    assert jobs[0].state == "blocked" and jobs[0].receipt["reason_code"] == "remediation_continuation_expired"
    assert jobs[0].retry_at is None and await flow.claim(h.sessions) is None


@pytest.mark.parametrize("failures,expired", [(0, False), (9, False), (0, True)])
async def test_unknown_effect_survives_errors_retry_exhaustion_and_expiry(continuation, failures, expired):
    h = continuation
    await h.handoff()
    await h.change_receipt(merge_workflow={"attempted": True})
    async with h.sessions() as db:
        await db.execute(
            update(ProductOperation).values(attempt_count=failures, **({"expires_at": datetime.now(UTC) - timedelta(seconds=1)} if expired else {}))
        )
        await db.commit()

    async def unavailable(*_):
        raise ConnectionError("read unavailable")

    await flow.run(h.sessions, await flow.claim(h.sessions), driver=unavailable, backend_factory=h.Backend)
    row, jobs = await h.read()
    assert jobs[0].state == "unknown" and row.receipt["merge_workflow"]["attempted"] is True
    assert (jobs[0].retry_at is None) == (expired or failures == 9)


async def test_cancelled_worker_recovers_original_merge_as_read_only(continuation, monkeypatch):
    h = continuation
    await h.handoff()
    identity = await flow.claim(h.sessions)
    effect_saved = asyncio.Event()

    async def interrupted(backend, _job):
        row = await backend.db.get(SecurityRemediation, KEY)
        row.receipt = {
            **row.receipt,
            "merge_workflow": {"attempted": True, "plan": {"operation_key": "original-only"}},
            "merge": {"state": "outcome_unknown"},
        }
        await backend.db.commit()
        effect_saved.set()
        await asyncio.Event().wait()

    worker = asyncio.create_task(flow.run(h.sessions, identity, driver=interrupted, backend_factory=h.Backend))
    await effect_saved.wait()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    _, jobs = await h.read()
    assert jobs[0].state == "running" and jobs[0].lease_owner == identity[2]
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
    reads = []

    async def reconcile(backend, *_args, **_kw):
        row = await backend.db.get(SecurityRemediation, KEY)
        assert row.receipt["merge_workflow"]["attempted"]
        reads.append(row.receipt["merge_workflow"]["plan"]["operation_key"])
        return {"merge": {"state": "merged", "merge_commit": "c" * 40}}

    monkeypatch.setattr("src.l5_security_remediation_merge.start", reconcile)
    monkeypatch.setattr("src.l5_security_remediation_rescan.start", AsyncMock(side_effect=AssertionError("unexpected scan")))
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    assert reads == ["original-only"] and (await h.read())[1][0].state == "complete"


async def test_lost_scan_reply_recovers_retained_run_instead_of_submitting_again(continuation, monkeypatch):
    h = continuation
    await h.handoff()
    # Change choices before a new handoff in a separate fixture would produce a
    # different intent. Keep this repair PR-only to isolate lost-response lookup.
    await h.change_receipt(rescan_workflow={"run_input": {"frozen": "input"}}, rescan_plan={"idempotency_key": "original-scan"})
    recovered = SimpleNamespace(run_id="original-candidate")
    lookup = AsyncMock(return_value=recovered)
    monkeypatch.setattr("src.l5_security_remediation_rescan.retained_run", lookup)
    monkeypatch.setattr("src.l5_security_remediation_rescan.start", AsyncMock(side_effect=AssertionError("second scan")))
    original_inspect = security_remediation.inspect

    async def observed(store, *args, **kw):
        assert kw["candidate_run_id"] == "original-candidate"
        # Candidate scope/result validation is separately exercised by the real
        # verification suite; here the driver must route the original identity.
        return {
            "task_observation": {"validated_commit": HEAD},
            "delivery_mode": "pull_request",
            "publication": {"head_revision": HEAD},
            "ci": {"head_revision": HEAD, "state": "passed", "reason_codes": []},
        }

    monkeypatch.setattr(security_remediation, "inspect", observed)
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    lookup.assert_awaited_once()
    assert (await h.read())[1][0].state == "complete"
    monkeypatch.setattr(security_remediation, "inspect", original_inspect)


async def test_capture_child_requires_own_lease_and_exact_parent_selection(continuation):
    h = continuation
    await h.handoff()
    await h.change_receipt(rescan_plan={"idempotency_key": "scan-key"}, rescan_workflow={"run_input": {"selected": "candidate"}})
    identity = await flow.claim(h.sessions)
    _, jobs = await h.read()
    job = jobs[0]
    scope = ContinuationScope(job.tenant_id, job.id, job.request_hash, aware(job.expires_at), lease_owner=identity[2])
    with context(scope):
        reference = capture_reference()
    child_identity = ("tenant", "capture-job", "capture-worker")
    request = {"continuation": reference, "admission_key": "scan-key", "run_input": {"selected": "candidate"}}
    async with h.sessions() as db:
        db.add(
            ProductOperation(
                tenant_id="tenant",
                id="capture-job",
                actor_id="owner",
                product_id="product",
                project_id="project",
                operation="captureL5Source",
                key_hash="c" * 64,
                request_hash=flow.digest(request),
                request=request,
                state="running",
                lease_owner=child_identity[2],
                lease_until=datetime.now(UTC) + timedelta(minutes=1),
                expires_at=job.expires_at,
            )
        )
        await db.execute(update(ProductOperation).where(ProductOperation.id == job.id).values(state="waiting", lease_owner=None, lease_until=None))
        await db.commit()
    async with h.sessions() as db:
        with capture_context(reference, child_identity):
            assert (await fence(db)).id == job.id
        await db.commit()
        await db.execute(update(ProductOperation).where(ProductOperation.id == "capture-job").values(lease_owner="replacement"))
        await db.commit()
        with capture_context(reference, child_identity), pytest.raises(HTTPException) as failure:
            await fence(db)
        assert failure.value.detail["code"] == "source_capture_lease_changed"


async def test_unconfigured_gateway_does_not_claim_or_stop_shared_work(monkeypatch):
    from src.l5_queue_registry import publisher

    monkeypatch.delenv("L5_WORK_QUEUE_URL", raising=False)
    monkeypatch.delenv("L5_DEPLOYMENT_ENV", raising=False)
    assert publisher("security") is None
    sessions = Mock(side_effect=AssertionError("Unconfigured gateway must not access continuation state"))
    assert await flow.claim(sessions) is None
    await flow.run(sessions, ("tenant", "job", "lease"))
    sessions.assert_not_called()
