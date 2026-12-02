"""Merge authorization, immutable intent and durable single-attempt journal."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.base import Base
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_remediation_merge as flow

HEAD = "b" * 40
RECEIPT = {
    "state": "pr_ready_unverified",
    "auto_rescan": False,
    "delivery_mode": "auto_merge",
    "fixed": False,
    "task_id": "task",
    "task_request": {},
    "publication": {"number": 1, "head_revision": HEAD},
}
BINDING = {
    "provider": "github",
    "connection_id": "installation:123",
    "repository": "example/app",
    "repository_id": "123",
    "base_branch": "main",
    "remediation_auto_merge": True,
}
FROZEN = {"alias": "app", "binding": BINDING}
PLAN = {"task_id": "task", "repository": FROZEN, "publication": RECEIPT["publication"], "operation_key": "retained"}


@pytest.mark.parametrize("rescan", [False, True])
def test_only_selected_completed_verification_can_merge(rescan):
    receipt = deepcopy(RECEIPT)
    if rescan:
        receipt.update(auto_rescan=True, fixed=True, state="verified_in_revision", verified_revision=HEAD)
    flow.require_ready(receipt)


@pytest.mark.parametrize(
    "change",
    [
        {"delivery_mode": "pull_request"},
        {"delivery_mode": None},
        {"auto_rescan": True},
        {"state": "task_pending"},
        {"state": "findings_remain", "auto_rescan": True},
        {"publication": None},
        {"auto_rescan": True, "fixed": True, "state": "verified_in_revision", "verified_revision": "c" * 40},
    ],
)
def test_unverified_or_unselected_merge_is_refused(change):
    with pytest.raises(HTTPException):
        flow.require_ready({**RECEIPT, **change})


@pytest.fixture
async def harness(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        row = SecurityRemediation(
            tenant_id="tenant", result_id="result", artifact_id="patch", actor_id="owner", receipt=deepcopy(RECEIPT), updated_at=datetime.now(UTC)
        )
        db.add(row)
        await db.commit()
        backend = SimpleNamespace(db=db, actor=SimpleNamespace(user_id="owner", org_id="tenant"))
        run = SimpleNamespace(tenant_id="tenant", product_id="product", project_id="project", configuration_id="config")
        version = SimpleNamespace(settings={"enabled": True, "continuum_delivery_mode": "auto_merge", "capabilities": ["vulnerability_remediation"]})
        owner = AsyncMock(return_value=(SimpleNamespace(configuration_id="config"), version))
        monkeypatch.setattr(flow, "_owner", owner)
        monkeypatch.setattr(flow, "source_repository", AsyncMock(return_value={k: v for k, v in BINDING.items() if k != "remediation_auto_merge"}))
        policy = {
            "status": "active",
            "task_scopes": ["read"],
            "allowed_personas": ["agent-task-gpt-developer"],
            "repositories": {"app": deepcopy(BINDING)},
        }
        store = SimpleNamespace(get=lambda **_: deepcopy(policy))
        journal = flow.Journal(backend, run, "result", "patch")
        yield SimpleNamespace(backend=backend, row=row, run=run, journal=journal, version=version, owner=owner, policy=policy, store=store)
    await engine.dispose()


async def test_current_owner_and_standing_repository_authority_required(harness):
    h = harness
    await flow.authorize(h.backend, h.run, FROZEN, policy_store=h.store)
    h.owner.assert_awaited()
    h.policy["repositories"]["app"]["remediation_auto_merge"] = False
    with pytest.raises(HTTPException) as failure:
        await flow.authorize(h.backend, h.run, FROZEN, policy_store=h.store)
    assert failure.value.detail["code"] == "remediation_merge_authority_changed"


@pytest.mark.parametrize("change", ["disabled", "pr_mode", "capability", "revoked", "persona", "scope", "owner"])
async def test_revoked_or_paused_authority_stops_merge(harness, change):
    h = harness
    if change == "disabled":
        h.version.settings["enabled"] = False
    if change == "pr_mode":
        h.version.settings["continuum_delivery_mode"] = "pull_request"
    if change == "capability":
        h.version.settings["capabilities"] = []
    if change == "revoked":
        h.policy["status"] = "revoked"
    if change == "persona":
        h.policy["allowed_personas"] = []
    if change == "scope":
        h.policy["task_scopes"] = []
    if change == "owner":
        h.owner.side_effect = HTTPException(404)
    with pytest.raises(HTTPException):
        await flow.authorize(h.backend, h.run, FROZEN, policy_store=h.store)


async def test_read_reconciliation_after_automation_revocation_preserves_ownership(harness):
    h = harness
    h.version.settings["enabled"] = False
    h.policy["status"] = "revoked"
    await flow.authorize(h.backend, h.run, FROZEN, policy_store=h.store, read_only=True)
    h.owner.side_effect = HTTPException(404)
    with pytest.raises(HTTPException):
        await flow.authorize(h.backend, h.run, FROZEN, policy_store=h.store, read_only=True)


async def test_journal_claim_replay_and_stale_observation_preserve_only_attempt(harness):
    h = harness
    await h.journal.prepare(RECEIPT, PLAN)
    attempt = {"state": "outcome_unknown", "head_revision": HEAD, "method": "squash", "reason_codes": ["merge_outcome_unconfirmed"]}
    assert await h.journal.claim(attempt, {"head_revision": HEAD})
    assert not await h.journal.claim(attempt, {"head_revision": "c" * 40})
    assert (await h.journal.record({"state": "blocked", "reason_codes": ["stale"]}))["merge"] == attempt
    assert (await h.journal.record(None))["merge"] == attempt
    merged = {"state": "merged", "head_revision": HEAD, "merge_commit": "d" * 40, "reason_codes": []}
    final = await h.journal.record(merged, after_attempt=True)
    assert final["merge_verified"] is True and final["fixed"] is False
    assert "merge_workflow" not in final
    assert (await h.journal.record(attempt, after_attempt=True)) == final


async def test_journal_refuses_concurrent_intent_edit(harness):
    h = harness
    h.row.receipt = {**h.row.receipt, "auto_rescan": True}
    await h.backend.db.commit()
    with pytest.raises(HTTPException):
        await h.journal.prepare(RECEIPT, PLAN)
    assert "merge_workflow" not in h.row.receipt


async def test_start_uses_trusted_task_binding_and_does_not_reinspect_attempted_closed_pr(harness, monkeypatch):
    h = harness
    h.backend.result_store = AsyncMock(return_value="store")
    monkeypatch.setattr(flow, "selection", AsyncMock(return_value=(None, h.run, None)))
    inspect = AsyncMock(return_value=deepcopy(RECEIPT))
    task = AsyncMock(return_value=({"publication": RECEIPT["publication"]}, FROZEN))
    authority = AsyncMock()
    monkeypatch.setattr(flow, "inspect", inspect)
    monkeypatch.setattr(flow, "task_observation", task)
    monkeypatch.setattr(flow, "authorize", authority)

    async def advance(**kwargs):
        await kwargs["authorize"]()
        await kwargs["claim"]({"state": "outcome_unknown", "head_revision": HEAD, "reason_codes": []}, {})
        return await kwargs["record"](None)

    mock = AsyncMock(side_effect=advance)
    monkeypatch.setattr(flow, "advance", mock)
    await flow.start(h.backend, "product", "project", "result", "patch")
    assert mock.call_args.kwargs["plan"]["repository"] == FROZEN
    assert mock.call_args.kwargs["attempted"] is False
    await flow.start(h.backend, "product", "project", "result", "patch")
    assert mock.call_args.kwargs["attempted"] is True
    assert inspect.await_count == task.await_count == 1
