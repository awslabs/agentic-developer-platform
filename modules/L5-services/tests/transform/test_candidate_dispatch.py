"""Direct candidate selection cannot execute ordinary work or widen admission."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.adapters.transform.qualification_candidate import ACTION, digest
from l5_services.api.bindings import _intent_hash
from l5_services.models import Binding, Configuration, Run
from l5_services.models.base import Base
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.workers.execution import lambda_handler
from l5_services.workers.transform_candidate_dispatch import REQUEST_KEY, dispatch_candidate, request_from_observation
from test_qualification_candidate import case


@pytest.fixture
async def candidate():
    _, _, selected = case()
    now = datetime.now(UTC)
    selected.update(action=ACTION, admitted_at=now.isoformat(), deadline_at=(now + timedelta(seconds=240)).isoformat())
    scope = selected["scope"]
    intent = SetupIntent(**scope, operation_id="operation-a", configuration_id="config-a", service_id="transform",
        actor_id="owner-a", idempotency_key="candidate-one", scope=scope, request=selected,
        binding_generation=1, authorization={"delegation_id": "grant-a", "delegation_revision": 1}, intent_hash="")
    intent.intent_hash = _intent_hash(intent)
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as db:
        await db.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        db.add(Configuration(**scope, configuration_id="config-a", service_id="transform", relationship_revision="1",
                             owner_id="owner-a", current_revision=2, handoff_state="linked"))
        await db.flush()
        db.add(intent)
        await db.flush()
        db.add(BindingOperation(tenant_id=scope["tenant_id"], operation_id=intent.operation_id, action=ACTION,
                                state="accepted", revision=1, gaps=[], attempts=0, reconcile_checks=0))
        db.add(SetupWork(tenant_id=scope["tenant_id"], operation_id=intent.operation_id, work_id="work-a",
                        generation=1, due_at=now, attempts=0, fence=0, dispatch_attempt_limit=1))
        await db.commit()
    request = request_from_observation({"operation_id": intent.operation_id, "action": ACTION, "selection": selected,
                                       "qualified": False, "normal_run_admitted": False})
    callback = AsyncMock()
    service = SimpleNamespace(service_id="transform", sessions=sessions, clock=lambda: now,
                              binding_authorize=None, transform_qualification_execute=callback)
    yield SimpleNamespace(sessions=sessions, request=request, service=service, callback=callback,
                          context=SimpleNamespace(get_remaining_time_in_millis=lambda: 300000), now=now)
    await engine.dispose()


@pytest.mark.parametrize("change", ["tenant_id", "product_id", "project_id", "operation_id", "request_sha256",
    "generation", "action", "intent_hash", "unbounded", "deadline", "expired", "short_invocation",
    "other_service", "missing_callback", "queue_event"])
async def test_direct_dispatch_rejects_wrong_or_unbounded_selection_without_claim(candidate, change):
    state = candidate
    if change in {"tenant_id", "product_id", "project_id", "operation_id", "request_sha256"}:
        state.request[REQUEST_KEY][change] = "f" * 64 if change == "request_sha256" else "foreign"
    elif change == "short_invocation":
        state.context.get_remaining_time_in_millis = lambda: 25000
    elif change == "other_service":
        state.service.service_id = "security"
    elif change == "missing_callback":
        state.service.transform_qualification_execute = None
    elif change == "queue_event":
        state.request["Records"] = []
    elif change == "expired":
        state.service.clock = lambda: state.now + timedelta(seconds=241)
    else:
        async with state.sessions() as db:
            intent = await db.get(SetupIntent, ("tenant-a", "operation-a"))
            if change == "generation":
                work = await db.get(SetupWork, ("tenant-a", "work-a"))
                work.generation = 2
            elif change == "intent_hash":
                intent.intent_hash = "b" * 64
            else:
                selected = deepcopy(intent.request)
                if change == "action":
                    intent.service_id = "security"
                    selected["action"] = "create"
                elif change == "unbounded":
                    selected["selection"]["deadline_seconds"] = 86400
                else:
                    selected["deadline_at"] = (state.now + timedelta(days=1)).isoformat()
                intent.request = selected
                intent.intent_hash = _intent_hash(intent)
                state.request[REQUEST_KEY]["request_sha256"] = digest(selected)
            await db.commit()
    with pytest.raises(ValueError):
        await dispatch_candidate(state.request, state.service, state.context)
    state.callback.assert_not_awaited()
    async with state.sessions() as db:
        assert (await db.get(SetupWork, ("tenant-a", "work-a"))).fence == 0
        assert not (await db.scalars(select(Run))).all()
        assert not (await db.scalars(select(Binding))).all()


async def test_existing_fenced_invocation_cannot_be_dispatched_again(candidate):
    async with candidate.sessions() as db:
        work = await db.get(SetupWork, ("tenant-a", "work-a"))
        work.lease_owner, work.fence, work.lease_until = "original-worker", 1, candidate.now + timedelta(seconds=300)
        await db.commit()
    result = await dispatch_candidate(candidate.request, candidate.service, candidate.context)
    assert result["state"] == "accepted" and result["work_state"] == "pending"
    candidate.callback.assert_not_awaited()
    async with candidate.sessions() as db:
        work = await db.get(SetupWork, ("tenant-a", "work-a"))
        assert work.lease_owner == "original-worker" and work.fence == 1


def test_lambda_dispatch_protocol_is_separate_from_queue_processing(monkeypatch):
    selected = SimpleNamespace(service_id="transform", execute=AsyncMock())
    dispatch = AsyncMock(return_value={"qualified": False})
    monkeypatch.setattr("l5_services.workers.transform_candidate_dispatch.dispatch_candidate", dispatch)
    event = {REQUEST_KEY: {"operation_id": "original"}}
    context = object()
    assert lambda_handler(event, context, service=selected) == {"qualified": False}
    dispatch.assert_awaited_once_with(event, selected, context)
    selected.execute.assert_not_awaited()
