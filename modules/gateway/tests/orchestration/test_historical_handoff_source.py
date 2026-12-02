"""Historical retirement preserves an earlier source attempt as provenance."""

# ruff: noqa: F811

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from src.orchestration.continuation import digest
from src.orchestration.dispatch_pass import attempt_run_id
from src.orchestration.models import OrchestrationAction, OrchestrationDecision
from tests.orchestration.test_completed_replacement_recovery import call, obsolete_handoff, prepare
from tests.orchestration.test_merge_controller import merge  # noqa: F401
from tests.orchestration.test_review_cycle import cycle, pg_server, pg_url, state, store, tick  # noqa: F401

pytestmark = [
    pytest.mark.parametrize("cycle", [{"plan_version": 2, "claim_generation": 2, "node_attempt": 3}], indirect=True),
    pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True),
]


async def test_historical_handoff_preserves_distinct_earlier_source(merge, monkeypatch):
    req, _ = await prepare(merge, monkeypatch, stalled=False)
    req.expected_attempt = 3
    _, decision_id, _ = await obsolete_handoff(merge)
    earlier_source = attempt_run_id(merge.node.id, 1)
    assert earlier_source != merge.binding.run_id
    async with merge.factory() as db:
        row = await db.get(OrchestrationDecision, decision_id)
        data = json.loads(row.reason)
        data["source_run_id"] = earlier_source
        data["snapshot"] = digest({k: v for k, v in data.items() if k != "snapshot"})
        await (await db.connection()).execute(
            update(OrchestrationDecision.__table__).where(OrchestrationDecision.__table__.c.id == decision_id).values(reason=json.dumps(data))
        )
        action = await db.scalar(select(OrchestrationAction).where(OrchestrationAction.kind == "review_cycle_dispatch"))
        action.detail = dict(action.detail, source_run_id=earlier_source)
        await db.commit()
    # This scenario checks provenance, so keep the finite recovery window
    # stable while preview and acceptance perform their independent reads.
    observed = datetime.now(UTC)

    class RecoveryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed.astimezone(tz) if tz is not None else observed.replace(tzinfo=None)

    monkeypatch.setattr("src.orchestration.released_reviewer_recovery.datetime", RecoveryClock)
    preview = await call(merge, req)
    assert preview["retired_handoff"]["decision_id"] == decision_id
    req.expected_snapshot = preview["snapshot"]
    await call(merge, req, accept=True)
    after = await state(merge)
    merge.identity = replace(merge.identity, claim_generation=after[1].generation)
    count = len(merge.calls)
    result = await tick(merge)
    assert result.effects_succeeded == 1
    assert len(merge.calls) == count + 1
    final = await state(merge)
    assert final[0].handoff_receipt_ref is None
    assert final[2].attempts == 3
    async with merge.factory() as db:
        data = json.loads((await db.get(OrchestrationDecision, decision_id)).reason)
        assert data["source_run_id"] == earlier_source
        assert data["prior_run_id"] == merge.binding.run_id
