"""Real PostgreSQL journals fence the one amendment while H evidence is retained."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from l5_services.api.results import create_results_router
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy import ForeignKeyConstraint, MetaData

from src import l5_security_continuation as continuation_flow
from src import l5_security_publication_amendment as flow
from src import l5_security_remediation_merge as merge
from src.products.models import ProductOperation
from src.tasks.records import payload_digest
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401
from tests.products.test_l5_security_continuation import HEAD, KEY, TASK, continuation  # noqa: F401

D = "d" * 40
ORIGINAL_BASIS = flow.original_basis


@pytest.fixture
async def amendment(continuation, monkeypatch):  # noqa: F811
    h = continuation
    h.original.admission["exclusions"] = ["ci"]
    h.original.input = {"sources": [{"record_revision": "a" * 40}]}
    original = {"frozen": {"binding": {}}, "manifest": {"tree": "e" * 40}}
    published = {"provider_head": HEAD, "number": 7, "branch": "repair", "url": "https://github.com/example/app/pull/7"}
    selection = {"expected_head": HEAD, "upstream_commit": "c" * 40, "paths": ["ci/check.py"]}
    plan = {
        "selection": selection,
        "original_publication": published,
        "original_plan_sha256": payload_digest(original),
        "correction_sha256": "f" * 64,
        "expected_tree": "e" * 40,
        "validation_projection_tree": "1" * 40,
        "scan_scope_tree": "2" * 40,
        "exclusions": ["ci"],
        "base_revision": "a" * 40,
    }
    proof = {
        "head_revision": D,
        "parent_revision": HEAD,
        "tree": plan["expected_tree"],
        "plan_sha256": payload_digest(plan),
        "correction_sha256": plan["correction_sha256"],
        "validation_projection_tree": plan["validation_projection_tree"],
        "scan_scope_tree": plan["scan_scope_tree"],
    }
    public = {"number": 7, "head_revision": HEAD, "branch": "repair", "url": published["url"], "validation_status": "passed"}
    await h.change_receipt(
        task_id=TASK,
        publication=public,
        publication_phase={"operation_id": "original-phase"},
        task_observation={"state": "failed", "validated_commit": HEAD},
        auto_rescan=True,
        delivery_mode="auto_merge",
        fixed=True,
        verified_revision=HEAD,
        state="verified_in_revision",
        rescan_plan={"immutable": "H"},
        rescan_workflow={"run": {"run_id": "H-scan"}},
    )
    monkeypatch.setattr(flow, "selection", AsyncMock(return_value=(None, h.original, None)))
    basis = AsyncMock(return_value=(original, published, {"observed": {}}))
    owner = AsyncMock()
    monkeypatch.setattr(flow, "original_basis", basis)
    monkeypatch.setattr("src.l5_security_publication.authorize", owner)
    fake = SimpleNamespace(
        prepare=AsyncMock(return_value=deepcopy(plan)),
        append=AsyncMock(return_value=deepcopy(proof)),
        reconcile=AsyncMock(return_value=deepcopy(proof)),
        verify=AsyncMock(return_value=deepcopy(proof)),
    )

    @asynccontextmanager
    async def provider(**kwargs):
        await kwargs["reauthorize"]()
        fake.reauthorize = kwargs["reauthorize"]
        yield fake

    monkeypatch.setattr(flow.core, "provider", provider)

    async def prepare():
        async with h.sessions() as db:
            return await flow.prepare(h.Backend(db), "product", "project", "result", "patch", selection)

    async def apply():
        async with h.sessions() as db:
            return await flow.apply(h.Backend(db), "product", "project", "result", "patch", {"plan_sha256": payload_digest(plan)})

    async def read():
        async with h.sessions() as db:
            return await db.get(ProductOperation, ("tenant", flow.identifier("tenant", TASK)))

    return SimpleNamespace(
        **h.__dict__,
        prepare=prepare,
        apply=apply,
        read_amendment=read,
        provider=fake,
        original_plan=original,
        plan=plan,
        proof=proof,
        selection=selection,
        owner_authority=owner,
        basis=basis,
    )


async def test_preparation_and_confirmation_retain_original_h_evidence(amendment):
    h = amendment
    original = deepcopy((await h.read())[0].receipt)
    prepared = await h.prepare()
    assert prepared["publication_amendment"]["state"] == "prepared"
    assert "head_revision" not in prepared["publication_amendment"] and "amended_publication" not in prepared
    assert h.provider.append.await_count == 0
    assert prepared["publication_amendment_evidence"]["plan"] == h.plan
    assert prepared["publication_amendment_evidence"]["plan_sha256"] == payload_digest(h.plan)
    assert "completion" not in prepared["publication_amendment_evidence"]

    async def append(plan):
        saved = await h.read_amendment()
        assert saved.state == "running" and saved.receipt["attempted"] is True
        await h.provider.reauthorize()
        return deepcopy(h.proof)

    h.provider.append.side_effect = append
    result = await h.apply()
    assert result["publication_amendment"]["state"] == "confirmed"
    assert result["amended_publication"]["head_revision"] == D
    assert result["amended_publication"]["validation_status"] == "inherited"
    assert result["publication_amendment"]["scan_revision"] == HEAD
    assert result["publication_amendment_evidence"]["completion"] == h.proof
    assert result["publication_amendment_evidence"]["completion_sha256"] == payload_digest(h.proof)
    row, _ = await h.read()
    for key in ("publication", "task_observation", "task_request", "verified_revision", "rescan_plan", "rescan_workflow"):
        assert row.receipt[key] == original[key]
    assert h.provider.append.await_count == 1
    assert sum(call.kwargs.get("verify_inventory", True) for call in h.basis.await_args_list) == 4
    await h.apply()
    assert h.provider.append.await_count == 1


async def test_unknown_response_reconciles_without_second_send(amendment):
    h = amendment
    await h.prepare()
    h.provider.append.side_effect = ConnectionError("private provider message")
    first = await h.apply()
    assert first["publication_amendment"]["state"] == "unknown"
    assert "head_revision" not in first["publication_amendment"] and "amended_publication" not in first
    assert "private" not in str(first)
    result = await h.apply()
    assert result["publication_amendment"]["state"] == "confirmed"
    assert h.provider.append.await_count == h.provider.reconcile.await_count == 1


async def test_rollback_of_real_orm_run_still_records_unknown_without_lazy_io(amendment, monkeypatch):
    h = amendment
    table = Run.__table__.to_metadata(MetaData())
    for constraint in list(table.constraints):
        if isinstance(constraint, ForeignKeyConstraint):
            table.constraints.remove(constraint)
    async with h.sessions() as db:
        async with db.bind.begin() as connection:
            await connection.run_sync(table.create)
        db.add(
            Run(
                **h.original.__dict__,
                service_id="security",
                configuration_revision=1,
                binding_id="binding",
                binding_generation=1,
                trigger_id="trigger",
                deadline_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()

    async def selected(store, *_):
        return None, await store.session.get(Run, ("tenant", "original")), None

    monkeypatch.setattr(flow, "selection", selected)
    await h.prepare()
    h.provider.append.side_effect = ConnectionError("D landed, reply lost")
    assert (await h.apply())["publication_amendment"]["state"] == "unknown"
    assert (await h.read_amendment()).state == "unknown"
    assert h.provider.append.await_count == 1


async def test_revoked_owner_after_claim_preserves_unknown_and_returns_no_evidence(amendment):
    h = amendment
    await h.prepare()

    async def append(_):
        h.owner_authority.side_effect = HTTPException(404, detail={"code": "not_found"})
        await h.provider.reauthorize()

    h.provider.append.side_effect = append
    with pytest.raises(HTTPException) as error:
        await h.apply()
    assert error.value.status_code == 404
    job = await h.read_amendment()
    assert job.state == "unknown" and job.receipt["attempted"] is True
    assert "completion" not in job.receipt


async def test_revoked_owner_during_preflight_reads_stops_before_durable_send_claim(amendment):
    h = amendment
    await h.prepare()

    async def read(**_):
        h.owner_authority.side_effect = HTTPException(404)
        return deepcopy(h.plan)

    h.provider.prepare.side_effect = read
    with pytest.raises(HTTPException):
        await h.apply()
    assert (await h.read_amendment()).state == "prepared"
    h.provider.append.assert_not_awaited()


async def test_unconfirmed_reconciliation_never_replays_even_when_ref_is_unchanged(amendment):
    h = amendment
    await h.prepare()
    h.provider.append.side_effect = ConnectionError()
    h.provider.reconcile.side_effect = HTTPException(409)
    for _ in range(3):
        result = await h.apply()
        assert result["publication_amendment"]["state"] == "unknown"
    assert h.provider.append.await_count == 1 and h.provider.reconcile.await_count == 2


@pytest.mark.parametrize("tamper", ["exclusions", "original", "owner", "fresh_plan", "claimed_merge"])
async def test_changed_authority_or_scope_stops_before_send(amendment, tamper):
    h = amendment
    await h.prepare()
    if tamper == "exclusions":
        h.original.admission["exclusions"] = ["other"]
    elif tamper == "original":
        h.original_plan["manifest"]["tree"] = "3" * 40
    elif tamper == "owner":
        h.owner_authority.side_effect = HTTPException(403)
    elif tamper == "fresh_plan":
        h.provider.prepare.return_value = {**h.plan, "expected_tree": "3" * 40}
    else:
        await h.change_receipt(merge_workflow={"attempted": True}, merge={"state": "outcome_unknown", "head_revision": HEAD})
    with pytest.raises(HTTPException):
        await h.apply()
    assert h.provider.append.await_count == 0 and (await h.read_amendment()).state == "prepared"


@pytest.mark.parametrize("state", ["queued", "merged", "outcome_unknown"])
async def test_possible_original_merge_effect_prevents_amendment_admission(amendment, state):
    h = amendment
    await h.change_receipt(merge={"state": state, "head_revision": HEAD})
    with pytest.raises(HTTPException):
        await h.prepare()
    assert await h.read_amendment() is None


async def test_prepared_amendment_blocks_racing_h_merge_claim(amendment):
    h = amendment
    old_plan = {"publication": {"head_revision": HEAD}}
    await h.change_receipt(merge_workflow={"plan": old_plan}, merge={"state": "pending", "head_revision": HEAD})
    await h.prepare()
    async with h.sessions() as db:
        journal = merge.Journal(h.Backend(db), h.original, "result", "patch")
        with pytest.raises(HTTPException):
            await journal.claim({"state": "outcome_unknown", "head_revision": HEAD}, {})
    assert not (await h.read())[0].receipt["merge_workflow"].get("attempted")
    await h.apply()
    row, _ = await h.read()
    assert "merge_workflow" not in row.receipt and "merge" not in row.receipt
    assert row.receipt["merge_history"][0]["merge_workflow"]["plan"] == old_plan


async def test_confirmed_equivalence_selects_d_without_relabeling_h_scan(amendment):
    h = amendment
    await h.prepare()
    receipt = await h.apply()
    merge.require_ready(receipt)
    async with h.sessions() as db:
        publication, proof = await flow.merge_publication(h.Backend(db), h.original, receipt)
    assert publication["head_revision"] == D
    assert proof["verified_revision"] == HEAD and proof["original_publication"]["head_revision"] == HEAD
    assert proof["base_revision"] == h.plan["base_revision"]
    flow.fence_merge(receipt, {"publication": publication, "amendment": proof})
    with pytest.raises(HTTPException):
        flow.fence_merge(receipt, {"publication": receipt["publication"]})


@pytest.mark.parametrize("new_workflow", [False, True])
async def test_late_h_observer_cannot_overwrite_archived_or_replacement_d_merge(amendment, new_workflow):
    h = amendment
    async with h.sessions() as stale_db:
        stale = merge.Journal(h.Backend(stale_db), h.original, "result", "patch")
        row, _ = await h.read()
        await stale.prepare(row.receipt, {"publication": row.receipt["publication"]})
        await h.prepare()
        confirmed = await h.apply()
        if new_workflow:
            async with h.sessions() as db:
                journal = merge.Journal(h.Backend(db), h.original, "result", "patch")
                publication, basis = await flow.merge_publication(h.Backend(db), h.original, confirmed)
                await journal.prepare(confirmed, {"publication": publication, "amendment": basis})
        before = deepcopy((await h.read())[0].receipt)
        await stale.record({"state": "blocked", "head_revision": HEAD, "reason_codes": ["merge_authority_unavailable"]})
        assert (await h.read())[0].receipt == before
        with pytest.raises(HTTPException):
            await stale.claim({"state": "outcome_unknown", "head_revision": HEAD}, {})
        await stale_db.rollback()
    after = (await h.read())[0].receipt
    assert after == before
    assert after["merge_history"][0]["merge_workflow"]["plan"]["publication"]["head_revision"] == HEAD


@pytest.mark.parametrize("amendment_state", ["prepared", "running", "unknown"])
async def test_native_controller_waits_for_amendment_then_starts_distinct_d_controller(amendment, monkeypatch, amendment_state):
    h = amendment
    old_merge = {"plan": {"publication": {"head_revision": HEAD}}}
    await h.change_receipt(merge_workflow=old_merge, merge={"state": "waiting", "head_revision": HEAD})
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY, with_for_update=True)
        pointer = await continuation_flow.enqueue(
            h.Backend(db), h.original, "result", "patch", row.receipt, publication_operation_id="original-phase"
        )
        row.receipt = {**row.receipt, "continuation": pointer}
        await db.commit()
    prepared = await h.prepare()
    if amendment_state != "prepared":
        async with h.sessions() as db:
            job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", TASK)))
            job.state, job.receipt = amendment_state, {"attempted": True}
            row = await db.get(SecurityRemediation, KEY)
            row.receipt = {**row.receipt, "publication_amendment": flow.status(job)}
            await db.commit()
    row, _ = await h.read()
    observed = {
        **row.receipt,
        "task_observation": {
            "state": "failed",
            "validated_commit": HEAD,
            "publication_phase": "completed",
            "phase_completion_receipt": "original-proof",
        },
    }
    monkeypatch.setattr("src.l5_security_publication.advance", AsyncMock(return_value=None))
    monkeypatch.setattr("l5_services.security_remediation.inspect", AsyncMock(return_value=observed))
    merge_call = AsyncMock(side_effect=AssertionError("H merge must wait for amendment"))
    monkeypatch.setattr(merge, "start", merge_call)
    await continuation_flow.run(h.sessions, await continuation_flow.claim(h.sessions), backend_factory=h.Backend)
    row, controllers = await h.read()
    prior = controllers[0]
    assert prior.id == pointer["operation_id"] and prior.state == "blocked"
    assert prior.receipt["stage"] == "waiting_merge" and prior.receipt["reason_code"] == "remediation_amendment_pending"
    merge_call.assert_not_awaited()
    result = await h.apply()
    assert result["publication_amendment"]["state"] == "confirmed"
    assert result["continuation"]["operation_id"] != prior.id
    assert result["continuation_history"][-1]["operation_id"] == prior.id
    assert result["publication_amendment"]["operation_id"] == prepared["publication_amendment"]["operation_id"]
    assert (await h.read())[0].receipt["rescan_workflow"] == row.receipt["rescan_workflow"]


async def test_stopped_unattempted_h_merge_gets_distinct_controller_and_retains_history(amendment):
    h = amendment
    old_merge = {"plan": {"publication": {"head_revision": HEAD}}}
    await h.change_receipt(merge_workflow=old_merge, merge={"state": "blocked", "head_revision": HEAD, "reason_codes": ["required_check_failed"]})
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY, with_for_update=True)
        backend = h.Backend(db)
        pointer = await continuation_flow.enqueue(backend, h.original, "result", "patch", row.receipt, publication_operation_id="original-phase")
        controller = await db.get(ProductOperation, ("tenant", pointer["operation_id"]))
        controller.state, controller.receipt = "blocked", {"stage": "waiting_merge", "reason_code": "required_check_failed"}
        row.receipt = {**row.receipt, "continuation": continuation_flow.status(controller)}
        await db.commit()
        old = {key: deepcopy(getattr(controller, key)) for key in ("id", "request", "receipt", "state", "expires_at", "updated_at")}
    await h.prepare()
    result = await h.apply()
    assert result["publication_amendment"]["state"] == "confirmed"
    assert result["continuation"]["operation_id"] != old["id"]
    assert result["continuation_history"][-1]["operation_id"] == old["id"]
    row, jobs = await h.read()
    assert row.receipt["merge_history"][0]["merge_workflow"] == old_merge
    prior = next(job for job in jobs if job.id == old["id"])
    assert all(getattr(prior, key) == value for key, value in old.items())
    following = next(job for job in jobs if job.id != old["id"])
    assert following.request["publication_amendment_operation_id"] == result["publication_amendment"]["operation_id"]


async def test_native_merge_prepares_exact_d_plan_with_h_scan_evidence(amendment, monkeypatch):
    h = amendment
    await h.prepare()
    receipt = await h.apply()
    monkeypatch.setattr(merge, "selection", AsyncMock(return_value=(None, h.original, None)))
    monkeypatch.setattr(merge, "inspect", AsyncMock(return_value=receipt))
    monkeypatch.setattr(
        merge, "task_observation", AsyncMock(return_value=({"publication": receipt["publication"]}, {"binding": {"provider": "github"}}))
    )
    monkeypatch.setattr(merge, "authorize", AsyncMock())

    async def advance(**arguments):
        plan = arguments["plan"]
        assert "actor" not in arguments  # GitHub retains its existing provider authority.
        assert plan["publication"]["head_revision"] == D
        assert plan["amendment"]["verified_revision"] == HEAD
        await arguments["authorize"]()
        return await arguments["record"]({"state": "waiting", "head_revision": D, "reason_codes": ["required_check_pending"]})

    monkeypatch.setattr(merge, "advance", advance)
    async with h.sessions() as db:
        result = await merge.start(h.Backend(db), "product", "project", "result", "patch")
    assert result["merge"]["head_revision"] == D and result["verified_revision"] == HEAD
    assert result["merge"]["state"] == "waiting" and result["fixed"] is True


async def test_concurrent_admission_has_one_journal_and_concurrent_apply_one_send(amendment):
    h = amendment
    results = await asyncio.gather(h.prepare(), h.prepare())
    assert results[0]["publication_amendment"] == results[1]["publication_amendment"]
    reached, release = asyncio.Event(), asyncio.Event()

    async def append(_):
        reached.set()
        await release.wait()
        return deepcopy(h.proof)

    h.provider.append.side_effect = append
    first = asyncio.create_task(h.apply())
    await reached.wait()
    try:
        # The source/root authorization transaction can serialize concurrent
        # requests. A second completed request may only observe the one result.
        second = asyncio.create_task(h.apply())
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert any(isinstance(result, dict) and result["publication_amendment"]["state"] == "confirmed" for result in results)
        assert h.provider.append.await_count == 1
    finally:
        release.set()
        await first


async def test_get_decoration_is_read_only_and_never_reconciles_unknown(amendment):
    h = amendment
    await h.prepare()
    h.provider.append.side_effect = ConnectionError()
    await h.apply()
    before = await h.read_amendment()
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY)
        result = await flow.decorate(h.Backend(db), h.original, row.receipt, lock_sources=False)
        assert result["publication_amendment"]["state"] == "unknown"
        assert not db.dirty
    after = await h.read_amendment()
    assert before.updated_at == after.updated_at and before.receipt == after.receipt
    h.provider.reconcile.assert_not_awaited()


async def test_lost_append_response_does_not_disrupt_existing_h_scan_controller(amendment, monkeypatch):
    h = amendment
    await h.change_receipt(state="rescan_pending", fixed=False, verified_revision=None, candidate_run_id="existing-H-scan")
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY, with_for_update=True)
        pointer = await continuation_flow.enqueue(
            h.Backend(db), h.original, "result", "patch", row.receipt, publication_operation_id="original-phase"
        )
        row.receipt = {**row.receipt, "continuation": pointer}
        await db.commit()
    await h.prepare()
    h.provider.append.side_effect = ConnectionError("D landed, response lost")
    assert (await h.apply())["publication_amendment"]["state"] == "unknown"
    inspect = AsyncMock(side_effect=AssertionError("Original H provider observation must wait for append reconciliation"))
    monkeypatch.setattr("l5_services.security_remediation.inspect", inspect)
    await continuation_flow.run(h.sessions, await continuation_flow.claim(h.sessions), backend_factory=h.Backend)
    row, controllers = await h.read()
    assert controllers[0].id == pointer["operation_id"] and controllers[0].state == "waiting"
    assert controllers[0].receipt["stage"] == "waiting_scan"
    assert controllers[0].receipt["reason_code"] == "remediation_amendment_pending"
    inspect.assert_not_awaited()
    result = await h.apply()
    assert result["publication_amendment"]["state"] == "confirmed"
    assert result["continuation"]["operation_id"] == pointer["operation_id"]
    assert result["candidate_run_id"] == "existing-H-scan" and result["fixed"] is False
    assert len((await h.read())[1]) == 1
    assert h.provider.append.await_count == h.provider.reconcile.await_count == 1


async def test_actual_status_get_after_confirmed_d_merge_is_read_only_and_does_not_observe_closed_pr(amendment):
    h = amendment
    await h.prepare()
    confirmed = await h.apply()
    async with h.sessions() as db:
        journal = merge.Journal(h.Backend(db), h.original, "result", "patch")
        publication, basis = await flow.merge_publication(h.Backend(db), h.original, confirmed)
        await journal.prepare(confirmed, {"publication": publication, "amendment": basis})
        await journal.claim({"state": "outcome_unknown", "head_revision": D}, {})
        await journal.record({"state": "merged", "head_revision": D, "merge_commit": "f" * 40}, after_attempt=True)
    before = deepcopy((await h.read())[0].receipt)
    h.provider.verify.side_effect = AssertionError("Ordinary GET must not observe an already merged PR")
    async with h.sessions() as db:
        backend = h.Backend(db)
        store = await backend.result_store()
        store.security_remediation_task.side_effect = AssertionError("GET must not reread original Task after merge")
        backend.result_store = AsyncMock(return_value=store)
        app = FastAPI()
        app.include_router(create_results_router(lambda: backend), prefix="/products/{product_id}/projects/{project_id}/services/{service_id}")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/products/product/projects/project/services/security/results/result/continuum-patches/patch/status")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert not db.dirty
        result = response.json()
        assert result["merge_verified"] is True and result["merge"]["head_revision"] == D
        assert result["publication"]["head_revision"] == result["verified_revision"] == HEAD
        assert result["amended_publication"]["head_revision"] == D
        assert result["publication_amendment_evidence"]["completion_sha256"] == payload_digest(h.proof)
    h.provider.verify.assert_not_awaited()
    assert (await h.read())[0].receipt == before


@pytest.mark.parametrize("tamper", [None, "head", "base", "not_attempted", "foreign_plan"])
async def test_direct_observation_after_merge_requires_exact_native_d_claim(amendment, monkeypatch, tamper):
    h = amendment
    await h.prepare()
    confirmed = await h.apply()
    async with h.sessions() as db:
        backend = h.Backend(db)
        journal = merge.Journal(backend, h.original, "result", "patch")
        publication, basis = await flow.merge_publication(backend, h.original, confirmed)
        plan = {"task_id": TASK, "repository": h.original_plan["frozen"], "publication": publication, "amendment": basis}
        await journal.prepare(confirmed, plan)
        await journal.claim({"state": "outcome_unknown", "head_revision": D}, {"head_revision": D, "base_revision": h.plan["base_revision"]})
        await journal.record({"state": "merged", "head_revision": D, "merge_commit": "f" * 40}, after_attempt=True)
    if tamper:
        row, _ = await h.read()
        workflow = deepcopy(row.receipt["merge_workflow"])
        if tamper == "head":
            workflow["evidence"]["head_revision"] = HEAD
        elif tamper == "base":
            workflow["evidence"]["base_revision"] = "0" * 40
        elif tamper == "not_attempted":
            workflow["attempted"] = False
        else:
            workflow["plan"]["publication"]["head_revision"] = HEAD
        await h.change_receipt(merge_workflow=workflow)
    monkeypatch.setattr(
        "src.agentauth.task_publication_continuation.completion_evidence",
        lambda **_: {"observed": {"publication": confirmed["publication"], "validated_commit": HEAD}},
    )
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY)
        observation = flow.observe(
            h.Backend(db), h.original, TASK, row.receipt["task_request"], {"operation_id": "original-phase"}, h.original_plan, lock_sources=False
        )
        if tamper:
            with pytest.raises(HTTPException):
                await observation
            h.provider.verify.assert_not_awaited()
        else:
            result = await observation
            assert result["observed"]["validated_commit"] == result["observed"]["publication"]["head_revision"] == HEAD
            assert result["observed"]["amended_publication"]["head_revision"] == D
            assert h.provider.verify.call_args.kwargs == {"head": D, "merged_commit": "f" * 40}


async def test_actual_status_get_after_lost_append_reply_retains_unknown_without_h_observation(amendment):
    h = amendment
    await h.prepare()
    h.provider.append.side_effect = ConnectionError("D landed, response lost")
    await h.apply()
    before = deepcopy((await h.read())[0].receipt)
    async with h.sessions() as db:
        backend = h.Backend(db)
        store = await backend.result_store()
        store.security_remediation_task.side_effect = AssertionError("H cannot be inspected while D outcome is unknown")
        backend.result_store = AsyncMock(return_value=store)
        app = FastAPI()
        app.include_router(create_results_router(lambda: backend), prefix="/products/{product_id}/projects/{project_id}/services/{service_id}")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/products/product/projects/project/services/security/results/result/continuum-patches/patch/status")
        assert response.status_code == 200 and not db.dirty
        result = response.json()
        assert result["publication_amendment"]["state"] == "unknown" and "amended_publication" not in result
        assert "completion" not in result["publication_amendment_evidence"]
        assert result["publication"]["head_revision"] == HEAD
    h.provider.reconcile.assert_not_awaited()
    assert (await h.read())[0].receipt == before


async def test_api_only_accepts_server_derived_plan_and_selected_attempt():
    backend = SimpleNamespace(security_remediation_amendment=AsyncMock(return_value={"state": "prepared"}))
    app = FastAPI()
    app.include_router(create_results_router(lambda: backend), prefix="/products/{product_id}/projects/{project_id}/services/{service_id}")
    prefix = "/products/p/projects/j/services/security/results/r/continuum-patches/a"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(prefix + "/publication-amendment-plan?attempt_id=selected", json={"expected_head": HEAD})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert backend.security_remediation_amendment.call_args.kwargs == {"prepare": True, "attempt_id": "selected"}
        assert (await client.post(prefix.replace("/security/", "/transform/") + "/publication-amendment", json={})).status_code == 404


@pytest.fixture
async def completed_amendment(amendment, monkeypatch):
    h = amendment
    from src import l5_security_publication as phase

    observed = {
        "state": "completed",
        "task_id": TASK,
        "validated_commit": HEAD,
        "completion_receipt": "native-completion",
        "publication": (await h.read())[0].receipt["publication"],
    }
    published = h.plan["original_publication"]
    h.original_plan.update(schema=flow.COMPLETED_BASIS, observed=observed, publication=published)
    h.plan["original_plan_sha256"] = payload_digest(h.original_plan)
    h.proof["plan_sha256"] = payload_digest(h.plan)
    h.provider.prepare.return_value = deepcopy(h.plan)
    for method in ("append", "reconcile", "verify"):
        getattr(h.provider, method).return_value = deepcopy(h.proof)
    basis = AsyncMock(return_value=(h.original_plan, published, {"observed": observed, "frozen": h.original_plan["frozen"]}))
    monkeypatch.setattr(flow, "original_basis", ORIGINAL_BASIS)
    monkeypatch.setattr("src.l5_security_remediation.completed_publication_basis", basis)
    monkeypatch.setattr(phase, "authorize_owner", h.owner_authority)
    monkeypatch.setattr(phase, "authorize", AsyncMock(side_effect=AssertionError("Failed Task recovery must not authorize completed amendments")))
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY)
        row.receipt = {
            key: value
            for key, value in row.receipt.items()
            if key not in {"publication_phase", "rescan_plan", "rescan_workflow", "verified_revision"}
        }
        row.receipt = {**row.receipt, "task_observation": observed, "auto_rescan": False, "fixed": False, "state": "pr_ready_unverified"}
        await db.commit()
    return SimpleNamespace(**h.__dict__, completed_basis=basis, observed=observed)


async def test_completed_task_amendment_preserves_native_completion_through_merge_observation(completed_amendment, monkeypatch):
    h = completed_amendment
    from src import l5_security_publication as phase

    native_reader = AsyncMock(side_effect=AssertionError("Original PR-head observer cannot certify amended completion"))
    monkeypatch.setattr("src.l5_security_remediation.task_observation", native_reader)
    before = deepcopy((await h.read())[0].receipt)
    await h.prepare()
    confirmed = await h.apply()
    await h.apply()
    assert h.provider.append.await_count == 1
    assert confirmed["amended_publication"]["head_revision"] == D
    assert "publication_phase" not in confirmed and "rescan_workflow" not in confirmed
    assert confirmed["task_observation"] == before["task_observation"]
    assert confirmed["publication"] == before["publication"]
    assert confirmed["fixed"] is False
    async with h.sessions() as db:
        observed, frozen = await phase.observation(
            h.Backend(db).actor, h.original, TASK, before["task_request"], db=db, with_repository=True, lock_sources=False
        )
        assert observed["state"] == "completed" and observed["completion_receipt"] == "native-completion"
        assert observed["validated_commit"] == HEAD and observed["amended_publication"]["head_revision"] == D
        assert frozen == h.original_plan["frozen"]
    assert h.completed_basis.await_args.kwargs["lock_sources"] is False
    native_reader.assert_not_awaited()
    h.provider.verify.assert_awaited()
    job = await h.read_amendment()
    merge_receipt = {
        "state": "merged",
        "head_revision": D,
        "merge_commit": "c" * 40,
    }
    workflow = {
        "attempted": True,
        "plan": {
            "task_id": TASK,
            "repository": frozen,
            "publication": confirmed["amended_publication"],
            "amendment": flow.merge_basis(job, confirmed),
        },
        "evidence": {"head_revision": D, "base_revision": h.plan["base_revision"]},
    }
    await h.change_receipt(merge=merge_receipt, merge_verified=True, merge_workflow=workflow)
    async with h.sessions() as db:
        observed = await phase.observation(h.Backend(db).actor, h.original, TASK, before["task_request"], db=db)
    assert observed["amended_publication"]["head_revision"] == D
    assert h.provider.verify.await_args.kwargs["merged_commit"] == "c" * 40
    assert h.provider.append.await_count == 1


@pytest.mark.parametrize("changed", ["completion", "publication", "scope", "owner", "unproven_merge"])
async def test_completed_amendment_rejects_changed_native_basis_and_unproven_merge(completed_amendment, changed):
    h = completed_amendment
    await h.prepare()
    if changed == "completion":
        h.original_plan["observed"]["completion_receipt"] = "other"
    elif changed == "publication":
        h.original_plan["publication"]["provider_head"] = "1" * 40
    elif changed == "scope":
        h.original_plan["frozen"]["binding"]["path_prefixes"] = ["elsewhere"]
    elif changed == "owner":
        h.owner_authority.side_effect = HTTPException(404)
    else:
        await h.apply()
        await h.change_receipt(merge={"state": "merged", "merge_commit": "c" * 40}, merge_verified=True)
        async with h.sessions() as db:
            with pytest.raises(HTTPException):
                await flow.observe_completed(h.Backend(db), h.original, TASK, (await h.read())[0].receipt["task_request"])
        return
    with pytest.raises(HTTPException):
        await h.apply()
    h.provider.append.assert_not_awaited()


@pytest.mark.parametrize("state", ["running", "validating", "failed", "cancelled"])
async def test_completed_basis_requires_actual_completed_task(monkeypatch, state):
    from src import l5_security_remediation as bridge

    monkeypatch.setattr(bridge, "_task_evidence", AsyncMock(return_value=({"state": state}, None, None, {})))
    with pytest.raises(HTTPException) as error:
        await bridge.completed_publication_basis(None, None, TASK, {}, db=None)
    assert error.value.detail["code"] == "remediation_amendment_completed_publication_required"


@pytest.mark.parametrize("reason", ["required_check_failed", "owner_stop", "remediation_publication_paused"])
async def test_completed_ci_amendment_continues_only_failed_checks(completed_amendment, reason):
    h = completed_amendment
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY)
        pointer = await continuation_flow.enqueue(h.Backend(db), h.original, "result", "patch", row.receipt)
        controller = await db.get(ProductOperation, ("tenant", pointer["operation_id"]))
        controller.state, controller.receipt = "blocked", {"stage": "waiting_ci", "reason_code": reason}
        old = {key: deepcopy(getattr(controller, key)) for key in ("id", "request", "receipt", "state", "expires_at", "updated_at")}
        row.receipt = {
            **row.receipt,
            "continuation": continuation_flow.status(controller),
            "merge_workflow": {"plan": {"publication": row.receipt["publication"]}},
            "merge": {"state": "blocked", "head_revision": HEAD, "reason_codes": [reason]},
        }
        await db.commit()
    await h.prepare()
    result = await h.apply()
    row, jobs = await h.read()
    assert result["auto_rescan"] is False and "candidate_run_id" not in result
    prior = next(job for job in jobs if job.id == old["id"])
    assert all(getattr(prior, key) == value for key, value in old.items())
    if reason == "required_check_failed":
        assert result["continuation"]["operation_id"] != prior.id and len(jobs) == 2
        following = next(job for job in jobs if job.id != prior.id)
        assert following.request["publication_amendment_operation_id"] == result["publication_amendment"]["operation_id"]
        assert "publication_operation_id" not in following.request
        assert row.receipt["task_id"] == TASK
    else:
        assert result["continuation"]["operation_id"] == prior.id and len(jobs) == 1
