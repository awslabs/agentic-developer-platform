"""Finite dispatch retains ordinary Product authority, native attempts and SQL fences."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from botocore.exceptions import EndpointConnectionError
import pytest
from sqlalchemy import select

from l5_services.api.bindings import _digest, _intent_hash
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.models.work import Work
from l5_services.well_architected_dispatch_protocol import (
    PROTOCOL, REQUEST_KEY, request_from_inspection, validate_request, validate_response,
)
from l5_services.workers.execution import AuthorityRevoked, lambda_handler
from l5_services.workers.well_architected_dispatch import dispatch_selected_work
from test_wa_runtime import NOW, SCOPE, assembled_worker


def inspection(kind="run", parent_id="run-example"):
    return {REQUEST_KEY: {"protocol": PROTOCOL, "action": "inspect",
                          "selection": {**SCOPE, "parent_kind": kind, "parent_id": parent_id}}}


@pytest.fixture
async def installed(tmp_path):
    engine, sessions, worker, provider, native, source, archive = await assembled_worker(tmp_path)
    state = SimpleNamespace(sessions=sessions, worker=worker, provider=provider, native=native,
                            source=source, archive=archive, clock=[NOW])
    worker.clock = lambda: state.clock[0]
    yield state
    await engine.dispose()


async def selected(state, event=None):
    event = event or inspection()
    observed = await dispatch_selected_work(event, state.worker, None)
    assert observed["outcome"] == "ready"
    return request_from_inspection(observed, event)


async def test_real_worker_dispatch_preserves_source_authority_and_original_attempt(installed):
    state = installed
    request = await selected(state)
    assert state.provider.starts == []
    state.worker.authorize = AsyncMock(wraps=state.worker.authorize)
    response = await dispatch_selected_work(request, state.worker, None)
    validate_response(response, request)
    assert response["outcome"] == "worker_completed" and response["worker_returned"] is True
    assert response["native_acceptance"] == response["release_qualification"] == "not_evaluated"
    assert response["parent_sha256"] == request[REQUEST_KEY]["parent_sha256"]
    assert response["work"]["state"] == "completed"
    state.source.read_source.assert_awaited_once()
    state.archive.get_archive.assert_awaited_once()
    state.worker.authorize.assert_awaited()
    assert len(state.provider.starts) == 1
    replay = await dispatch_selected_work(request, state.worker, None)
    assert replay["outcome"] == "noop" and replay["reason"] == "stale_inspection"
    assert len(state.provider.starts) == 1
    async with state.sessions() as session:
        attempts = (await session.scalars(select(WorkerAttempt))).all()
        assert len(attempts) == 1 and attempts[0].status == "accepted"
        works = (await session.scalars(select(Work))).all()
        assert len(works) == 2  # Only the normal worker creates its durable successor.


@pytest.mark.parametrize("change", ["tenant_id", "product_id", "project_id", "parent_id", "worker_service",
                                   "parent_service", "unadmitted", "observed", "admission_scope", "parent_hash",
                                   "work_id", "generation", "ambiguous_work", "changed_input"])
async def test_foreign_or_changed_selection_cannot_execute(installed, change):
    state = installed
    request = await selected(state)
    if change in {"tenant_id", "product_id", "project_id", "parent_id"}:
        request[REQUEST_KEY]["selection"][change] = "foreign"
    elif change == "worker_service":
        state.worker.service_id = "security"
    elif change == "parent_hash":
        request[REQUEST_KEY]["parent_sha256"] = "b" * 64
    elif change in {"work_id", "generation"}:
        request[REQUEST_KEY]["work"][change] = "foreign" if change == "work_id" else 2
    else:
        async with state.sessions() as session:
            run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
            if change == "parent_service":
                run.service_id = "security"
            elif change == "unadmitted":
                run.admission = None
            elif change == "observed":
                run.origin = "native_observed"
            elif change == "admission_scope":
                run.admission = {**run.admission, "scope": {**SCOPE, "product_id": "foreign"}}
            elif change == "changed_input":
                run.input = {**run.input, "changed": True}
            else:
                session.add(Work(tenant_id="foreign", work_id="work-example", run_id="foreign", kind="submit",
                                 generation=1, step=0, due_at=NOW, fence=0, attempts=0))
            await session.commit()
    with pytest.raises(ValueError):
        await dispatch_selected_work(request, state.worker, None)
    assert not state.provider.starts
    async with state.sessions() as session:
        assert (await session.get(Work, (SCOPE["tenant_id"], "work-example"))).fence == 0


@pytest.mark.parametrize("change,reason", [("future", "not_due"), ("lease", "leased"),
                                           ("completed", "completed"), ("blocked", "blocked"),
                                           ("fence", "stale_inspection")])
async def test_due_and_fence_noops_preserve_work(installed, change, reason):
    request = await selected(installed)
    async with installed.sessions() as session:
        work = await session.get(Work, (SCOPE["tenant_id"], "work-example"))
        if change == "future":
            work.due_at = NOW + timedelta(minutes=1)
        elif change == "lease":
            work.lease_until = NOW + timedelta(minutes=1)
        elif change == "completed":
            work.completed_at = NOW
        elif change == "blocked":
            work.blocked_at = NOW
        else:
            work.fence = 1
        await session.commit()
    response = await dispatch_selected_work(request, installed.worker, None)
    assert response["outcome"] == "noop" and response["reason"] == reason
    assert response["worker_returned"] is None and not installed.provider.starts
    validate_response(response, request)


async def test_inspection_reports_future_and_empty_work_without_admitting_anything(installed):
    async with installed.sessions() as session:
        work = await session.get(Work, (SCOPE["tenant_id"], "work-example"))
        work.due_at = NOW + timedelta(minutes=1)
        await session.commit()
    result = await dispatch_selected_work(inspection(), installed.worker, None)
    assert result["outcome"] == "noop" and result["reason"] == "not_due"
    with pytest.raises(ValueError):
        request_from_inspection(result, inspection())
    async with installed.sessions() as session:
        work = await session.get(Work, (SCOPE["tenant_id"], "work-example"))
        work.completed_at = NOW
        await session.commit()
    result = await dispatch_selected_work(inspection(), installed.worker, None)
    assert result["outcome"] == "noop" and result["reason"] == "no_current_work"
    assert result["work"] is None and not installed.provider.starts


async def test_uncertain_start_retains_one_attempt_and_reconciles_original_generation(installed):
    state = installed
    request = await selected(state)
    original_start = state.provider.start_agent_recommendation_generation

    def lost_response(**kwargs):
        original_start(**kwargs)
        raise EndpointConnectionError(endpoint_url="https://example.invalid")

    state.provider.start_agent_recommendation_generation = lost_response
    state.provider.list_agent_recommendation_generations = lambda **kwargs: {"items": [
        {"id": "original-generation", "profileArn": state.provider.native["profile_arn"],
         "name": state.provider.native["name"], "createdAt": NOW}] if state.provider.starts else []}
    response = await dispatch_selected_work(request, state.worker, None)
    assert response["parent_state"] == "outcome_unknown"
    assert (await dispatch_selected_work(request, state.worker, None))["outcome"] == "noop"
    state.clock[0] += timedelta(minutes=10)
    reconcile = await selected(state)
    assert reconcile[REQUEST_KEY]["work"]["work_id"] != request[REQUEST_KEY]["work"]["work_id"]
    response = await dispatch_selected_work(reconcile, state.worker, None)
    assert response["outcome"] == "worker_completed" and response["parent_state"] == "running"
    assert len(state.provider.starts) == 1
    async with state.sessions() as session:
        attempt = (await session.scalars(select(WorkerAttempt))).one()
        assert attempt.reconcile_checks == 1 and attempt.native_job_ref["generation_id"] == "original-generation"


async def setup_intent(state):
    authorization = {"delegation_id": "delegation-example", "delegation_revision": 1,
                     "role_qualification_hash": _digest(None)}
    async with state.sessions() as session:
        run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
        intent = SetupIntent(**SCOPE, service_id="well_architected", operation_id="setup-example",
                             actor_id="actor-example", idempotency_key="original-setup",
                             configuration_id=run.configuration_id, scope=SCOPE,
                             request={"action": "create", "configuration_revision": 1},
                             authorization=authorization, intent_hash="")
        intent.intent_hash = _intent_hash(intent)
        session.add(intent)
        session.add(BindingOperation(tenant_id=SCOPE["tenant_id"], operation_id=intent.operation_id,
                                    action="create", state="outcome_unknown", revision=2, gaps=[], attempts=1))
        session.add(SetupWork(tenant_id=SCOPE["tenant_id"], operation_id=intent.operation_id,
                              work_id="setup-work", generation=1, due_at=NOW, fence=0))
        await session.commit()
        verified = {"configuration_id": run.configuration_id, "configuration_revision": 1,
                    "scope": SCOPE, "authorization": authorization}
    return verified


@pytest.mark.parametrize("denied", [False, True])
async def test_setup_uses_real_worker_authority_and_reconciles_without_recreating(installed, denied):
    verified = await setup_intent(installed)
    provider = SimpleNamespace(create=AsyncMock(), reconcile=AsyncMock(return_value=None))
    authorize = AsyncMock(return_value=(verified, provider))
    if denied:
        authorize.side_effect = AuthorityRevoked()
    installed.worker.binding_authorize = authorize
    request = await selected(installed, inspection("setup", "setup-example"))
    result = await dispatch_selected_work(request, installed.worker, None)
    validate_response(result, request)
    authorize.assert_awaited_once()
    provider.create.assert_not_awaited()
    assert result["parent_sha256"] == request[REQUEST_KEY]["parent_sha256"]
    if denied:
        assert result["outcome"] == "worker_incomplete" and result["work"]["state"] == "blocked"
        provider.reconcile.assert_not_awaited()
    else:
        assert result["outcome"] == "worker_completed" and result["parent_state"] == "outcome_unknown"
        provider.reconcile.assert_awaited_once()
    assert (await dispatch_selected_work(request, installed.worker, None))["outcome"] == "noop"
    async with installed.sessions() as session:
        operation = await session.get(BindingOperation, (SCOPE["tenant_id"], "setup-example"))
        assert operation.attempts == 1 and operation.reconcile_checks == (0 if denied else 1)


async def test_changed_setup_intent_and_cross_table_work_collision_are_rejected(installed):
    await setup_intent(installed)
    request = await selected(installed, inspection("setup", "setup-example"))
    async with installed.sessions() as session:
        intent = await session.get(SetupIntent, (SCOPE["tenant_id"], "setup-example"))
        intent.intent_hash = "a" * 64
        await session.commit()
    with pytest.raises(ValueError, match="immutable setup"):
        await dispatch_selected_work(request, installed.worker, None)
    async with installed.sessions() as session:
        work = await session.get(SetupWork, (SCOPE["tenant_id"], "setup-work"))
        work.work_id = "work-example"
        await session.commit()
    with pytest.raises(ValueError, match="ambiguous"):
        await dispatch_selected_work(inspection(), installed.worker, None)
    assert not installed.provider.starts


def test_protocol_and_lambda_do_not_treat_queue_ack_as_execution(monkeypatch):
    request = inspection()
    with pytest.raises(ValueError):
        validate_request({**request, "Records": []})
    with pytest.raises(ValueError):
        request_from_inspection({"outcome": "ready"}, request)
    changed = deepcopy(request)
    changed[REQUEST_KEY]["credentials"] = "not-authority"
    with pytest.raises(ValueError):
        validate_request(changed)
    worker = SimpleNamespace(service_id="well_architected", execute=AsyncMock())
    dispatch = AsyncMock(return_value={"outcome": "noop"})
    monkeypatch.setattr("l5_services.workers.well_architected_dispatch.dispatch_selected_work", dispatch)
    context = object()
    assert lambda_handler(request, context, service=worker) == {"outcome": "noop"}
    dispatch.assert_awaited_once_with(request, worker, context)
    worker.execute.assert_not_awaited()
