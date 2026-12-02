"""PostgreSQL admission, immutable history and single-send recovery fences."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src import l5_security_publication_ref_recovery as recovery
from src.agentauth.github_provider import ProviderFailure, ProviderRequestError
from src.products.models import ProductOperation
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401
from tests.products.test_l5_security_continuation import TASK, continuation  # noqa: F401
from tests.products.test_l5_security_publication import flow, phase, publication  # noqa: F401


@pytest.fixture
async def refused_publication(publication, monkeypatch):  # noqa: F811
    h = publication
    await h.start()
    error = ProviderRequestError("private provider response", failure=ProviderFailure("refused", 403))
    error.publication_stage = "ref_create"
    h.publisher.side_effect = error
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    async with h.sessions() as db:
        source = await db.get(ProductOperation, ("tenant", phase.identifier("tenant", TASK)))
        source.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        h.source_snapshot = recovery.snapshot(source)
    row, jobs = await h.read()
    h.controller_snapshot = recovery.snapshot(next(j for j in jobs if j.id == row.receipt["continuation"]["operation_id"]))
    h.recover = AsyncMock(return_value={"status": "verified", "source_task_id": TASK})
    monkeypatch.setattr(phase.core, "recover", h.recover)

    async def read_recovery():
        async with h.sessions() as db:
            source = await phase.read_job(db, h.actor, h.original, TASK, row.receipt["task_request"])
            return await recovery.read_job(db, source)

    h.read_recovery = read_recovery
    return h


async def assert_immutable(h):
    async with h.sessions() as db:
        original = await db.get(ProductOperation, ("tenant", h.source_snapshot["id"]))
        controller = await db.get(ProductOperation, ("tenant", h.controller_snapshot["id"]))
        assert recovery.snapshot(original) == h.source_snapshot
        assert recovery.snapshot(controller) == h.controller_snapshot


@pytest.mark.parametrize("lock_sources", [True, False])
async def test_ref_recovery_eligibility_preserves_observer_lock_mode(refused_publication, lock_sources):
    h = refused_publication
    row, _ = await h.read()
    async with h.sessions() as db:
        result = await flow.decorate(h.Backend(db), h.original, "result", "patch", row.receipt, lock_sources=lock_sources)
    assert result["publication_ref_recovery_available"] is True
    assert h.authorize.await_args.kwargs == {"read_only": True, "lock_sources": lock_sources}
    h.recover.assert_not_awaited()
    await assert_immutable(h)


async def test_concurrent_owner_admission_is_additive_and_deterministic(refused_publication):
    h = refused_publication
    first, second = await asyncio.gather(h.start(), h.start())
    assert first["publication_phase"]["state"] == "unknown"
    assert first["publication_ref_recovery"]["operation_id"] == second["publication_ref_recovery"]["operation_id"]
    assert first["continuation"]["operation_id"] == second["continuation"]["operation_id"]
    assert first["continuation"]["operation_id"] != h.controller_snapshot["id"]
    assert first["publication_ref_recovery"]["prior_git_objects"] == "may_exist"
    assert first["task_observation"]["state"] == "failed"
    assert len(first["continuation_history"]) == 2
    h.recover.assert_not_awaited()
    await assert_immutable(h)


async def test_recovery_claim_commits_before_send_with_same_plan_and_branch(refused_publication):
    h = refused_publication
    await h.start()

    async def send(**kwargs):
        stored = await h.read_recovery()
        assert stored.state == "running" and stored.receipt["attempted"] is True
        assert stored.receipt["original_ref_outcome"] == "definitively_refused"
        assert kwargs["operation_id"] == h.source_snapshot["id"]
        assert kwargs["plan"] == h.plan
        await kwargs["reauthorize"]()
        await kwargs["pre_ref"]()
        return {"status": "verified", "source_task_id": TASK}

    h.recover.side_effect = send
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    stored = await h.read_recovery()
    assert stored.state == "confirmed"
    assert h.recover.await_count == 1 and h.publisher.await_count == 1
    assert h.preflight.await_count == 7  # initial publication + two each at admission, claim, and immediately before ref
    await assert_immutable(h)


@pytest.mark.parametrize(
    "diagnostic",
    [
        {"stage": "ref_create", "category": "rate_limited", "http_status": 403},
        {"stage": "ref_create", "category": "timeout", "http_status": None},
        {"stage": "ref_create", "category": "provider_unavailable", "http_status": 503},
        {"stage": "pull_request_create", "category": "refused", "http_status": 403},
        {"stage": "commit_create", "category": "refused", "http_status": 403},
    ],
)
async def test_other_unknowns_cannot_admit_a_recovery(refused_publication, diagnostic):
    h = refused_publication
    async with h.sessions() as db:
        source = await db.get(ProductOperation, ("tenant", h.source_snapshot["id"]))
        source.receipt = {**source.receipt, "diagnostic": diagnostic}
        await db.commit()
    response = await h.start()
    assert response.get("publication_ref_recovery_available") is False
    assert "publication_ref_recovery" not in response
    assert await h.read_recovery() is None
    assert await flow.claim(h.sessions) is None


@pytest.mark.parametrize("failure", [ConnectionError("sensitive body"), ProviderRequestError("forbidden", failure=ProviderFailure("refused", 403))])
async def test_failed_recovery_never_rearms_or_creates_third_publication(refused_publication, failure):
    h = refused_publication
    if isinstance(failure, ProviderRequestError):
        failure.publication_stage = "ref_create"
    h.recover.side_effect = failure
    await h.start()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    stored = await h.read_recovery()
    assert stored.state == "unknown"
    assert stored.receipt["outcome"] == ("ref_definitively_refused" if isinstance(failure, ProviderRequestError) else "ambiguous")
    first = recovery.snapshot(stored)
    repeated = await h.start()
    assert repeated["publication_phase"]["state"] == "unknown" and repeated["publication_ref_recovery"]["state"] == "unknown"
    assert recovery.snapshot(await h.read_recovery()) == first
    assert await flow.claim(h.sessions) is None and h.recover.await_count == 1
    assert "sensitive" not in str(stored.receipt)
    await assert_immutable(h)


@pytest.mark.parametrize("fault", ["lease", "source", "evidence", "absence", "owner"])
async def test_fresh_preconditions_stop_before_recovery_send(refused_publication, fault):
    h = refused_publication
    if fault == "lease":
        async with h.sessions() as db:
            source = await db.get(ProductOperation, ("tenant", h.source_snapshot["id"]))
            source.lease_until = datetime.now(UTC) + timedelta(seconds=300)
            await db.commit()
        response = await h.start()
        assert "publication_ref_recovery" not in response
        return
    if fault == "source":
        await h.start()
        async with h.sessions() as db:
            source = await db.get(ProductOperation, ("tenant", h.source_snapshot["id"]))
            source.receipt = {**source.receipt, "unexpected": "changed"}
            await db.commit()
        await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    else:
        if fault == "evidence":
            h.prepare.return_value = {**h.plan, "audit_snapshot": "changed"}
        elif fault == "absence":
            h.preflight.side_effect = HTTPException(409, detail={"code": "visible_branch"})
        else:
            h.authorize.side_effect = HTTPException(403, detail={"code": "revoked"})
        with pytest.raises(HTTPException):
            await h.start()
    h.recover.assert_not_awaited()


async def test_unknown_recovery_cannot_become_completion_by_copying_original_receipt(refused_publication):
    h = refused_publication
    await h.start()
    async with h.sessions() as db:
        source = await db.get(ProductOperation, ("tenant", h.source_snapshot["id"]))
        assert await recovery.completion(db, source) is None
        job = await recovery.read_job(db, source)
        job.state = "confirmed"
        job.receipt = {"attempted": True, "completion": {"publication": {"ref_recovery_operation_id": "another-operation"}}}
        await db.commit()
        with pytest.raises(HTTPException):
            await recovery.completion(db, source)


async def test_native_evidence_change_during_last_absence_stops_before_ref(refused_publication):
    h = refused_publication
    await h.start()
    reached_ref = []

    async def send(**kwargs):
        await kwargs["pre_ref"]()
        reached_ref.append(True)

    h.recover.side_effect = send
    h.prepare.side_effect = lambda *a, **kw: {**h.plan, "audit_snapshot": "changed"} if h.preflight.await_count >= 7 else deepcopy(h.plan)
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    assert reached_ref == [] and (await h.read_recovery()).state == "unknown"
    assert await flow.claim(h.sessions) is None
    await assert_immutable(h)
