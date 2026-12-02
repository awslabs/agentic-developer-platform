"""Exercise the durable incident journal through Task, CI, merge and recovery."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import ConfigurationVersion

from src import l5_devops_remediation as flow
from src.l5_devops_delivery import observe
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401
from tests.products.test_l5_devops_remediation import incident  # noqa: F401

HEAD = "b" * 40
MERGED = "c" * 40


@pytest.fixture
async def delivery(incident, monkeypatch):  # noqa: F811
    h = incident
    h.observation.side_effect = observe
    frozen, expected = h.repository.return_value
    observed = {
        "state": "completed",
        "validated_commit": HEAD,
        "publication": {
            "provider": "gitlab",
            "number": 1,
            "url": "https://example.test/app/-/merge_requests/1",
            "head_revision": HEAD,
            "branch": "task-branch",
        },
    }
    published = {"provider_head": HEAD, "number": 1}
    h.evidence = AsyncMock(return_value=(observed, frozen, published, expected))
    monkeypatch.setattr("src.l5_task_evidence.task_evidence", h.evidence)
    h.publication = AsyncMock(return_value=published)
    monkeypatch.setattr("src.agentauth.task_repository_publication.observe_task_change", h.publication)
    h.ci = AsyncMock(return_value={"state": "passed", "head_revision": HEAD, "reason_codes": []})
    monkeypatch.setattr("src.agentauth.task_repository_ci.observe", h.ci)
    h.protected = AsyncMock()
    monkeypatch.setattr("src.l5_devops_recovery.verify_protected", h.protected)
    h.merge = AsyncMock()
    monkeypatch.setattr("src.agentauth.task_repository_merge.advance", h.merge)
    h.recovery = AsyncMock(return_value={"state": "verified", "deployment": {"state": "passed", "commit": MERGED}})
    monkeypatch.setattr("src.l5_devops_recovery.observe_recovery", h.recovery)

    async def auto():
        async with h.sessions() as db:
            v = await db.get(ConfigurationVersion, ("tenant", "config", 1))
            s = deepcopy(v.settings)
            s["devops"]["remediation"].update(delivery_mode="auto_merge", recovery={"pipeline_jobs": ["deploy", "recovery"]})
            v.settings = s
            await db.commit()

    h.auto = auto
    await flow.discover(h.sessions)
    await h.tick()
    await h.tick()
    return h


async def test_pull_request_mode_never_merges_or_claims_recovery(delivery):
    h = delivery
    await h.tick()
    job = await h.job()
    assert job.state == "complete" and job.receipt["stage"] == "ready_for_review", h.errors
    h.merge.assert_not_awaited()
    h.recovery.assert_not_awaited()
    assert len(h.admitted) == 1


@pytest.mark.parametrize("state", ["pending", "blocked"])
async def test_ci_gate_cannot_be_skipped(delivery, state):
    h = delivery
    await h.auto()
    h.ci.return_value["state"] = state
    await h.tick()
    assert (await h.job()).state == ("waiting" if state == "pending" else "blocked"), h.errors
    h.merge.assert_not_awaited()
    h.recovery.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["unvalidated", "foreign_repository", "changed_publication", "forged_evidence"])
async def test_unproven_task_cannot_merge(delivery, invalid):
    h = delivery
    await h.auto()
    values = deepcopy(h.evidence.return_value)
    if invalid == "unvalidated":
        values[0]["validated_commit"] = None
    if invalid == "foreign_repository":
        values[1]["alias"] = "other"
    if invalid == "changed_publication":
        h.publication.return_value = {"provider_head": "d" * 40}
    if invalid == "forged_evidence":
        h.evidence.side_effect = HTTPException(409, detail={"code": "detached_validation_unconfirmed"})
    h.evidence.return_value = values
    await h.tick()
    assert (await h.job()).state == "blocked"
    h.merge.assert_not_awaited()


async def test_lost_merge_ack_reconciles_original_attempt_then_verifies_recovery(delivery):
    h = delivery
    await h.auto()
    calls = []
    unknown = {"state": "outcome_unknown", "head_revision": HEAD, "reason_codes": ["lost_ack"]}

    async def merge(**kw):
        calls.append(kw["attempted"])
        if not kw["attempted"]:
            assert await kw["claim"](unknown, {"head_revision": HEAD})
            assert not await kw["claim"](unknown, {"head_revision": HEAD})
            assert (await kw["record"](None))["merge"] == unknown
            raise TimeoutError("provider accepted but acknowledgement lost")
        assert kw["prior"] == unknown
        return await kw["record"]({"state": "merged", "head_revision": HEAD, "merge_commit": MERGED, "reason_codes": []}, after_attempt=True)

    h.merge.side_effect = merge
    await h.tick()
    assert (await h.job()).receipt["merge_workflow"]["attempted"] is True
    await h.tick()
    job = await h.job()
    assert job.receipt["stage"] == "deployment" and job.state == "waiting", h.errors
    await h.tick()
    job = await h.job()
    assert job.receipt["stage"] == "recovered" and job.state == "complete", h.errors
    assert calls == [False, True] and len(h.admitted) == 1
    assert h.recovery.call_args.args[3]["merge"]["merge_commit"] == MERGED
    h.protected.assert_awaited_once()


async def test_pause_between_preparation_and_merge_blocks_effect(delivery):
    h = delivery
    await h.auto()
    await h.disable()
    await h.tick()
    assert (await h.job()).state == "blocked"
    h.merge.assert_not_awaited()
