"""Native Product phase admission/leases preserve the original failed Task."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from l5_services.api.results import create_results_router
from sqlalchemy import update

from src import l5_security_continuation as flow
from src import l5_security_publication as phase
from src.agentauth.task_repository_publication import task_publication_branch
from src.l5_continuation_context import digest
from src.products.models import ProductOperation
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401
from tests.products.test_l5_security_continuation import HEAD, KEY, TASK, continuation  # noqa: F401

REAL_AUTHORIZE = phase.authorize


@pytest.fixture
async def publication(continuation, monkeypatch, request):  # noqa: F811
    h = continuation
    plan = {
        "schema": "task-retained-publication-plan/v1",
        "source_task_id": TASK,
        "frozen": {"binding": {}},
        "audit_snapshot": "a" * 64,
        "requirements": [{"name": "tests"}, {"name": "lint"}],
        "validation_receipts": [{"check": "tests"}, {"check": "lint"}],
    }
    prepare = AsyncMock(return_value=deepcopy(plan))
    authorize = AsyncMock()
    monkeypatch.setattr(phase, "retained_plan", prepare)
    monkeypatch.setattr(phase, "authorize", authorize)
    monkeypatch.setattr(phase, "selection", AsyncMock(return_value=(None, h.original, None)))
    original_reader = AsyncMock(
        side_effect=lambda *a, **kw: (deepcopy(h.observation), None) if kw.get("with_repository") else deepcopy(h.observation)
    )
    monkeypatch.setattr("src.l5_security_remediation.task_observation", original_reader)
    preflight = AsyncMock(return_value={"absence": True})
    monkeypatch.setattr("src.agentauth.task_publication_visibility.observe_stopped_publication", preflight)
    publisher = AsyncMock(return_value={"status": "verified", "source_task_id": TASK})
    monkeypatch.setattr(phase.core, "publish", publisher)
    h.observation.update(state="failed", error={"code": "task_failed", "message": "Original Task stopped"})
    if getattr(request, "param", False):
        await h.change_receipt(auto_rescan=True)
    await h.handoff()
    old_identity = await flow.claim(h.sessions)
    await flow.run(h.sessions, old_identity, backend_factory=h.Backend)
    row, jobs = await h.read()
    assert jobs[0].state == "blocked"
    old = deepcopy(jobs[0].__dict__)

    async def start():
        async with h.sessions() as db:
            return await phase.start(h.Backend(db), "product", "project", "result", "patch")

    async def read():
        async with h.sessions() as db:
            job = await db.get(ProductOperation, ("tenant", phase.identifier("tenant", TASK)))
            return job

    return SimpleNamespace(
        **h.__dict__,
        start=start,
        read_phase=read,
        publisher=publisher,
        prepare=prepare,
        authorize=authorize,
        preflight=preflight,
        old=old,
        plan=plan,
        original_reader=original_reader,
    )


async def test_explicit_phase_keeps_failed_task_and_old_blocked_operation(publication):
    h = publication
    first = await h.start()
    second = await h.start()
    row, jobs = await h.read()
    assert len(jobs) == 2 and row.receipt["task_id"] == TASK
    assert row.receipt["task_observation"]["state"] == "failed"
    assert first["publication_phase"] == second["publication_phase"]
    assert first["continuation"]["operation_id"] != h.old["id"]
    assert first["continuation"]["stage"] == "waiting_publication"
    assert row.receipt["continuation_history"][0]["operation_id"] == h.old["id"]
    original = next(job for job in jobs if job.id == h.old["id"])
    for key in ("state", "request", "receipt", "expires_at", "updated_at"):
        assert getattr(original, key) == h.old[key]
    assert h.publisher.await_count == 0
    assert "plan" not in first["publication_phase"] and "manifest" not in first["publication_phase"]


async def test_send_claim_is_durable_and_checks_are_not_reexecuted(publication):
    h = publication
    await h.start()
    identity = await flow.claim(h.sessions)

    async def publish(**kwargs):
        stored = await h.read_phase()
        assert stored.state == "running" and stored.receipt["attempted"] is True
        assert kwargs["operation_id"] == stored.id
        assert kwargs["plan"] == h.plan
        await kwargs["reauthorize"]()
        return {"status": "verified", "source_task_id": TASK}

    h.publisher.side_effect = publish
    await flow.run(h.sessions, identity, backend_factory=h.Backend)
    result = await h.read_phase()
    assert result.state == "confirmed"
    assert h.publisher.await_count == 1 and h.preflight.await_count == 1
    assert h.prepare.await_count >= 4  # admission, before/after absence, confirmation
    row, jobs = await h.read()
    fresh = next(job for job in jobs if job.id != h.old["id"])
    assert fresh.state == "waiting" and fresh.receipt["stage"] == "waiting_validation"
    assert row.receipt["task_observation"]["state"] == "failed"
    assert (fresh.lease_until is None) and result.request_hash == digest(result.request)


async def test_lost_reply_is_unknown_and_never_republished(publication):
    h = publication
    await h.start()
    h.publisher.side_effect = ConnectionError("private provider details")
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    stored = await h.read_phase()
    assert stored.state == "unknown" and h.publisher.await_count == 1
    assert stored.receipt["operation_id"] == stored.id
    assert stored.receipt["branch"] == task_publication_branch(TASK, stored.id)
    assert len(stored.receipt["plan_sha256"]) == 64
    assert stored.receipt["diagnostic"] == {"stage": "publication", "category": "unclassified", "http_status": None}
    replay = await h.start()
    assert replay["publication_phase"]["state"] == "unknown"
    assert await flow.claim(h.sessions) is None
    assert h.publisher.await_count == 1 and "private" not in str(stored.receipt)


async def test_abandoned_claim_becomes_unknown_without_send(publication):
    h = publication
    await h.start()
    identity = await flow.claim(h.sessions)
    async with h.sessions() as db:
        job = await db.get(ProductOperation, ("tenant", phase.identifier("tenant", TASK)))
        job.state, job.receipt = "running", {"attempted": True}
        job.lease_owner, job.lease_until = "lost-worker", datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    await flow.run(h.sessions, identity, backend_factory=h.Backend)
    assert (await h.read_phase()).state == "unknown"
    h.publisher.assert_not_awaited()


async def test_changed_evidence_after_absence_does_not_claim_or_publish(publication):
    h = publication
    await h.start()

    async def changed(**_):
        h.prepare.return_value = {**h.plan, "audit_snapshot": "b" * 64}
        return {}

    h.preflight.side_effect = changed
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    stored = await h.read_phase()
    assert stored.state == "queued" and not stored.receipt.get("attempted")
    h.publisher.assert_not_awaited()


async def test_native_operator_stop_is_not_rearmed(publication):
    h = publication
    async with h.sessions() as db:
        await db.execute(update(ProductOperation).values(receipt={"stage": "waiting_task", "reason_code": "security_owner_pause"}))
        await db.commit()
    with pytest.raises(HTTPException) as error:
        await h.start()
    assert error.value.detail["code"] == "remediation_continuation_not_stopped"
    assert await h.read_phase() is None


async def test_phase_identity_is_bound_to_exact_task_request_and_scope(publication):
    h = publication
    await h.start()
    async with h.sessions() as db:
        with pytest.raises(HTTPException):
            await phase.read_job(db, h.actor, h.original, TASK, {"different": True})
        with pytest.raises(HTTPException):
            await phase.read_job(db, SimpleNamespace(org_id="tenant", user_id="other"), h.original, TASK, {"inputs": {"board": "frozen"}})


async def test_only_service_verified_phase_passes_original_failed_task_gate(publication):
    h = publication
    await h.start()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    h.observation.update(validated_commit=HEAD)  # An unqualified field is insufficient.
    await h.due()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    _, jobs = await h.read()
    assert next(job for job in jobs if job.id != h.old["id"]).state == "blocked"


@pytest.mark.parametrize("publication", [True], indirect=True)
async def test_verified_phase_continues_selected_native_scan_without_task_restart(publication, monkeypatch):
    h = publication
    await h.start()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    h.observation.update(
        validated_commit=HEAD, publication_phase="completed", phase_completion_receipt="verified-phase", publication={"head_revision": HEAD}
    )
    scan = AsyncMock(return_value={"state": "rescan_preparing"})
    monkeypatch.setattr("src.l5_security_remediation_rescan.start", scan)
    await h.due()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    assert scan.await_count == 1 and h.publisher.await_count == 1
    _, jobs = await h.read()
    fresh = next(job for job in jobs if job.id != h.old["id"])
    assert fresh.state == "waiting" and fresh.receipt["stage"] == "waiting_scan"
    assert h.observation["state"] == "failed"


async def test_publication_route_accepts_no_caller_success_evidence():
    backend = SimpleNamespace(security_remediation_publication=AsyncMock(return_value={"saved": True}))
    app = FastAPI()
    app.include_router(create_results_router(lambda: backend), prefix="/{product_id}/{project_id}/{service_id}")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/product/project/security/results/result/continuum-patches/patch/publication-continue?attempt_id=chosen"
        assert (await client.post(path, json={"validated_commit": HEAD})).status_code == 422
        assert (await client.post(path.replace("/security/", "/finops/"), json={})).status_code == 404
        response = await client.post(path, json={})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    backend.security_remediation_publication.assert_awaited_once_with("product", "project", "result", "patch", attempt_id="chosen")


@pytest.fixture
async def authority(publication, monkeypatch):
    """Use real phase authorization, frozen policy matching and native lease fence."""
    h = publication
    from src.agentauth.task_repository_policy import freeze_repository

    settings = {"enabled": True, "capabilities": ["vulnerability_remediation"]}
    h.owner.return_value = (SimpleNamespace(configuration_id="configuration"), SimpleNamespace(settings=settings))
    member = AsyncMock()
    monkeypatch.setattr("src.admin.membership_revocation.require_not_revoked_context", member)
    policy = {
        "status": "active",
        "allowed_personas": ["agent-task-gpt-developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {
            "app": {
                "provider": "github",
                "connection_id": "installation:123",
                "repository_id": "456",
                "repository": "org/repo",
                "base_branch": "main",
            }
        },
    }
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore", lambda: SimpleNamespace(get=lambda **_: deepcopy(policy)))
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "true")
    frozen = freeze_repository({"repository_binding": "app"}, policy)
    h.plan["frozen"] = frozen
    h.prepare.return_value = deepcopy(h.plan)
    # The old admitted Task request is immutable across the new operation.
    async with h.sessions() as db:
        from l5_services.models.security_remediation import SecurityRemediation

        row = await db.get(SecurityRemediation, KEY)
        row.receipt = {**row.receipt, "task_request": {**row.receipt["task_request"], "persona": "agent-task-gpt-developer"}}
        old = await db.get(ProductOperation, ("tenant", h.old["id"]))
        old.request = {**old.request, "intent_sha256": digest(flow.intent(row.receipt))}
        old.request_hash = digest(old.request)
        await db.commit()
    monkeypatch.setattr(phase, "authorize", REAL_AUTHORIZE)
    return SimpleNamespace(**h.__dict__, settings=settings, policy=policy, member=member)


@pytest.mark.parametrize("revoked", ["admission", "worker", "configuration", "capability", "membership", "owner", "source", "policy", "repository"])
async def test_current_authority_change_prevents_publication_claim(authority, monkeypatch, revoked):
    h = authority
    await h.start()
    if revoked in {"admission", "worker"}:
        monkeypatch.setenv("ADP_TASK_API_" + revoked.upper() + "_ENABLED", "false")
    elif revoked == "configuration":
        h.settings["enabled"] = False
    elif revoked == "capability":
        h.settings["capabilities"] = []
    elif revoked == "membership":
        h.member.side_effect = HTTPException(403, detail={"code": "revoked"})
    elif revoked == "owner":
        h.owner.side_effect = HTTPException(404, detail={"code": "not_found"})
    elif revoked == "source":
        h.original_reader.side_effect = HTTPException(404, detail={"code": "not_found"})
    elif revoked == "policy":
        h.policy["status"] = "suspended"
    else:
        h.policy["repositories"]["app"]["repository_id"] = "789"
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    h.publisher.assert_not_awaited()
    assert not (await h.read_phase()).receipt.get("attempted")


async def test_lease_expiry_between_claim_and_effect_prevents_provider_write(authority):
    h = authority
    await h.start()
    identity = await flow.claim(h.sessions)
    effects = []

    async def provider(**kwargs):
        # Claim has committed, so another transaction can expire its authority.
        async with h.sessions() as db:
            await db.execute(
                update(ProductOperation).where(ProductOperation.id == identity[1]).values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
            )
            await db.commit()
        await kwargs["reauthorize"]()
        effects.append("provider-write")

    h.publisher.side_effect = provider
    await flow.run(h.sessions, identity, backend_factory=h.Backend)
    assert effects == [] and (await h.read_phase()).state == "unknown"
    assert h.publisher.await_count == 1


async def test_revocation_between_claim_and_effect_is_enforced(authority):
    h = authority
    await h.start()
    effects = []

    async def provider(**kwargs):
        h.policy["repositories"]["app"]["repository_id"] = "789"
        await kwargs["reauthorize"]()
        effects.append("provider-write")

    h.publisher.side_effect = provider
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    assert effects == [] and (await h.read_phase()).state == "unknown"


@pytest.mark.parametrize("lock_sources", [True, False])
async def test_observer_keeps_failed_state_and_requires_verified_phase_evidence(publication, monkeypatch, lock_sources):
    h = publication
    await h.start()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    observer = AsyncMock(
        return_value={"observed": {"state": "failed", "validated_commit": HEAD, "publication_phase": "completed"}, "frozen": h.plan["frozen"]}
    )
    monkeypatch.setattr(phase.core, "observe", observer)
    monkeypatch.setattr("src.l5_integration.GatewayConfigurationBackend", h.Backend)
    row, _ = await h.read()
    async with h.sessions() as db:
        observed = await phase.observation(h.actor, h.original, TASK, row.receipt["task_request"], db=db, lock_sources=lock_sources)
        assert h.original_reader.await_args.kwargs["lock_sources"] is lock_sources
        await observer.await_args.kwargs["reauthorize"]()
        assert h.authorize.await_args.kwargs == {"read_only": True, "lock_sources": lock_sources}
        assert observed["state"] == "failed" and observed["validated_commit"] == HEAD
        assert observed["error"]["code"] == "task_failed"
    assert observer.await_count == 1
    h.prepare.return_value = {**h.plan, "audit_snapshot": "changed"}
    async with h.sessions() as db:
        with pytest.raises(HTTPException) as error:
            await phase.observation(h.actor, h.original, TASK, row.receipt["task_request"], db=db)
        assert error.value.detail["code"] == "remediation_publication_evidence_changed"
    assert observer.await_count == 1


async def test_successful_merge_status_does_not_reopen_closed_pr(publication):
    h = publication
    await h.start()
    await flow.run(h.sessions, await flow.claim(h.sessions), backend_factory=h.Backend)
    await h.change_receipt(merge_workflow={"attempted": True}, merge={"state": "merged", "head_revision": HEAD})
    async with h.sessions() as db:
        from l5_services.security_remediation import inspect

        store = await h.Backend(db).result_store()
        store.security_remediation_task.side_effect = AssertionError("Closed PR must use the retained merge journal")
        saved = await inspect(store, "result", "patch", refresh=True, persist=False)
        assert saved["merge"]["state"] == "merged"
        assert saved["publication_phase"]["state"] == "confirmed"
        store.security_remediation_task.assert_not_awaited()


async def test_concurrent_owner_requests_share_one_phase_and_continuation(publication):
    h = publication
    first, second = await asyncio.gather(h.start(), h.start())
    assert first["publication_phase"]["operation_id"] == second["publication_phase"]["operation_id"]
    assert first["continuation"]["operation_id"] == second["continuation"]["operation_id"]
    _, jobs = await h.read()
    assert len(jobs) == 2  # Original blocked continuation and its fresh publication continuation.
    h.publisher.assert_not_awaited()
