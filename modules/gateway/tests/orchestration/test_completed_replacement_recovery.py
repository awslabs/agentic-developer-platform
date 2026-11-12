"""A released successful reviewer cannot lend its verdict to a replacement PR."""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError
from src.orchestration.models import OrchestrationAcceptedPlan
from src.orchestration.released_reviewer_recovery import request_recovery
from tests.orchestration.test_merge_controller import merge, replace_implementation  # noqa: F401
from tests.orchestration.test_protected_merge_recovery import legacy_stall, stranded
from tests.orchestration.test_review_cycle import ORG, cycle, pg_server, pg_url, state, store, tick  # noqa: F401

pytestmark = pytest.mark.parametrize("cycle", [{"plan_version": 2, "claim_generation": 2}], indirect=True)


async def call(ctx, request, *, accept=False):
    async with ctx.factory() as db:
        result = await request_recovery(
            db, org_id=ORG, node_id=ctx.node.id, actor_id="human", actor_role="owner", request=request, accept=accept, services=ctx.service
        )
        if accept:
            await db.commit()
        return result


async def prepare(merge, monkeypatch, *, stalled=True, same_head=False):  # noqa: F811
    async with merge.factory() as db:
        plan = await db.get(OrchestrationAcceptedPlan, merge.plan.id)
        plan.accepted_by_decision_id = merge.approval.id
        await db.commit()
    monkeypatch.setattr(
        "src.orchestration.released_reviewer_recovery.require_budget",
        AsyncMock(
            return_value={
                "chain_cap_usd": "25",
                "run_cap_usd": "10",
                "flow_cap_usd": "25",
            }
        ),
    )
    req, raw = await stranded(merge, status="blocked")
    await replace_implementation(merge, monkeypatch, same_head=same_head)
    if stalled:
        await legacy_stall(merge)
    req.mode = "review_released_reviewer"
    req.expected_head_sha = merge.head
    return req, raw


@pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True)
@pytest.mark.parametrize("same_head", [False, True])
@pytest.mark.parametrize("stalled", [False, True])
async def test_completed_replacement_gets_one_fresh_review(merge, monkeypatch, stalled, same_head):  # noqa: F811
    req, raw = await prepare(merge, monkeypatch, stalled=stalled, same_head=same_head)
    before = await state(merge)
    calls = len(merge.calls)
    preview = await call(merge, req)
    assert preview["completed_replacement"] is True
    assert (await state(merge))[2].state == ("failed" if stalled else "running")
    req.expected_snapshot = preview["snapshot"]
    accepted = await call(merge, req, accept=True)
    assert accepted["accepted"] and accepted["created"]
    assert not (await call(merge, req, accept=True))["created"]
    after = await state(merge)
    assert after[2].state == "running" and after[2].attempts == before[2].attempts
    assert after[0].id == before[0].id and after[0].attempts == before[0].attempts
    assert after[0].phase == "awaiting_review" and after[0].claim_generation == before[0].claim_generation + 1
    assert after[1].state == "held" and after[1].generation == before[1].generation + 1
    assert merge.store._read(f"TENANT#{ORG}", f"EXEC#{req.expected_run_id}") == raw
    merge.identity = replace(merge.identity, claim_generation=after[1].generation)
    result = await tick(merge)
    assert len(merge.calls) == calls + 1, result
    envelope = merge.calls[-1]
    assert envelope["persona"] == "agent-codex-reviewer"
    assert envelope["review_expect"]["pr_number"] == 78
    assert envelope["review_expect"]["expected_head_sha"] == merge.head
    assert envelope["review_cycle_input"]["action"] == "review"
    assert envelope["review_cycle_input"]["findings"] == []
    await tick(merge)
    assert len(merge.calls) == calls + 1
    final = await state(merge)
    assert final[2].attempts == before[2].attempts and final[2].state != "passed"


@pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True)
@pytest.mark.parametrize(
    "change",
    [
        "head",
        "pending",
        "claim_generation",
        "claim_owner",
        "release_reason",
        "previous_binding",
        "terminal_active",
        "terminal_failed",
        "parent",
        "stall_actor",
        "budget",
        "grant_revoked",
    ],
)
async def test_replacement_accept_rechecks_every_boundary(merge, monkeypatch, change):  # noqa: F811
    from sqlalchemy import select

    from src.orchestration.models import (
        OrchestrationDecision,
        OrchestrationExecution,
        OrchestrationPullRequestBinding,
        OrchestrationWorkClaim,
    )
    from src.orchestration.review_cycle import CycleBlockedError

    req, raw = await prepare(merge, monkeypatch)
    req.expected_snapshot = (await call(merge, req))["snapshot"]
    before = await state(merge)
    calls = len(merge.calls)
    if change == "head":
        monkeypatch.setattr(merge.service, "head", AsyncMock(return_value="f" * 40))
    elif change == "budget":
        monkeypatch.setattr(
            "src.orchestration.released_reviewer_recovery.require_budget", AsyncMock(side_effect=CycleBlockedError("retained_budget_exhausted"))
        )
    elif change.startswith("terminal_") or change == "parent":
        if change == "terminal_active":
            raw["status"] = {"S": "active"}
        elif change == "terminal_failed":
            raw["terminal_outcome"] = {"S": "failed"}
        else:
            raw["parent_principal"] = {"S": "another-parent#1"}
        merge.store.client.put_item(TableName=merge.store.table, Item=raw)
    elif change == "grant_revoked":
        monkeypatch.setattr(merge.store, "live_grant", Mock(side_effect=BootstrapRefusedError("revoked")))
    else:
        async with merge.factory() as db:
            claim = await db.get(OrchestrationWorkClaim, before[1].id)
            execution = await db.get(OrchestrationExecution, before[0].id)
            if change == "pending":
                execution.pending_action_key = "unresolved-effect"
            elif change == "claim_generation":
                claim.generation += 1
            elif change == "claim_owner":
                claim.owner_ref = "other-flow"
            elif change == "release_reason":
                claim.release_reason = "failed"
            elif change == "previous_binding":
                old = await db.scalar(select(OrchestrationPullRequestBinding).where(OrchestrationPullRequestBinding.state == "superseded"))
                old.superseded_reason = ""
            else:
                event = await db.scalar(select(OrchestrationDecision).where(OrchestrationDecision.kind == "node_stalled"))
                db.add(
                    OrchestrationDecision(
                        org_id=event.org_id,
                        flow_id=event.flow_id,
                        node_id=event.node_id,
                        kind=event.kind,
                        actor_id="other-actor",
                        actor_role="engine",
                        actor_kind="service",
                        from_state="running",
                        to_state="failed",
                        reason=event.reason,
                    )
                )
            await db.commit()
    with pytest.raises(CycleBlockedError):
        await call(merge, req, accept=True)
    after = await state(merge)
    assert after[2].state == "failed" and after[2].attempts == before[2].attempts
    assert after[1].state == "released" and after[1].active_run_id is None
    assert len(merge.calls) == calls
    async with merge.factory() as db:
        assert not await db.scalar(select(OrchestrationDecision.id).where(OrchestrationDecision.kind == "released_reviewer_recovery"))


@pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True)
@pytest.mark.parametrize("change", ["head", "terminal", "budget"])
async def test_accepted_replacement_rechecks_before_publication(merge, monkeypatch, change):  # noqa: F811
    from src.orchestration.review_cycle import CycleBlockedError

    req, raw = await prepare(merge, monkeypatch)
    req.expected_snapshot = (await call(merge, req))["snapshot"]
    await call(merge, req, accept=True)
    after = await state(merge)
    merge.identity = replace(merge.identity, claim_generation=after[1].generation)
    count = len(merge.calls)
    if change == "head":
        monkeypatch.setattr(merge.service, "head", AsyncMock(return_value="f" * 40))
    elif change == "terminal":
        raw["terminal_outcome"] = {"S": "failed"}
        merge.store.client.put_item(TableName=merge.store.table, Item=raw)
    else:
        monkeypatch.setattr(
            "src.orchestration.released_reviewer_recovery.require_budget", AsyncMock(side_effect=CycleBlockedError("retained_budget_exhausted"))
        )
    await tick(merge)
    assert len(merge.calls) == count
    final = await state(merge)
    assert final[2].attempts == after[2].attempts and final[2].state != "passed"
