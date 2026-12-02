"""Owner acceptance reuses one failed Task/MR while preserving merge gates."""

from types import SimpleNamespace

import pytest

from src import l5_devops_completion_reconciliation as recovery
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401
from tests.products.test_l5_devops_delivery import delivery  # noqa: F401
from tests.products.test_l5_devops_remediation import OWNER, TASK, incident  # noqa: F401


@pytest.fixture
async def stopped(delivery, monkeypatch):  # noqa: F811
    h = delivery
    h.evidence.return_value[0]["state"] = "failed"
    await h.tick()
    assert (await h.job()).state == "blocked"
    h.evidence.return_value[0]["completion_reconciliation"] = {"schema": "test-native-proof", "report": {"summary": "Validated retained repair."}}
    monkeypatch.setattr(recovery, "repository", h.repository)
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "true")

    async def reconcile(body):
        async with h.sessions() as db:
            backend = h.backend_factory(db, SimpleNamespace(user_id=OWNER, org_id="tenant"))
            return await recovery.reconcile(backend, "product", "project", "result", {"task_id": TASK, **body})

    h.reconcile = reconcile
    return h


async def test_preview_is_read_only_and_acceptance_continues_same_task_once(stopped):
    h = stopped
    prior = await h.job()
    preview = await h.reconcile({"apply": False})
    assert preview["state"] == "ready" and preview["task_state"] == "failed" and not preview["task_resumed"]
    assert (await h.job()).receipt == prior.receipt and (await h.job()).state == "blocked"
    accepted = await h.reconcile({"apply": True, "expected_snapshot": preview["snapshot"]})
    assert accepted["state"] == "accepted" and accepted["remediation"]["state"] == "waiting"
    await h.tick()
    job = await h.job()
    assert job.state == "complete" and job.receipt["stage"] == "ready_for_review", h.errors
    replay = await h.reconcile({"apply": True, "expected_snapshot": preview["snapshot"]})
    assert replay["remediation"]["state"] == "complete" and len(h.admitted) == 1
    assert job.receipt["completion_reconciliation"]["original_stop"]["reason_code"] == "devops_remediation_task_failed"
    h.merge.assert_not_awaited()


@pytest.mark.parametrize("fault", ["snapshot", "pause", "provider", "evidence", "worker_pause"])
async def test_reconciliation_never_overrides_changed_proof_or_native_gates(stopped, monkeypatch, fault):
    h = stopped
    preview = await h.reconcile({"apply": False})
    snapshot = preview["snapshot"]
    if fault == "snapshot":
        snapshot = "0" * 64
    elif fault == "pause":
        await h.disable()
    elif fault == "provider":
        h.publication.return_value = {"provider_head": "changed"}
    elif fault == "evidence":
        h.evidence.return_value[0]["completion_reconciliation"]["report"]["summary"] = "Changed evidence"
    else:
        monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "false")
    with pytest.raises(Exception):
        await h.reconcile({"apply": True, "expected_snapshot": snapshot})
    assert (await h.job()).state == "blocked" and len(h.admitted) == 1
    h.merge.assert_not_awaited()


async def test_reconciled_publication_still_requires_current_ci(stopped):
    h = stopped
    await h.auto()
    preview = await h.reconcile({"apply": False})
    await h.reconcile({"apply": True, "expected_snapshot": preview["snapshot"]})
    h.ci.return_value["state"] = "blocked"
    await h.tick()
    assert (await h.job()).state == "blocked", h.errors
    h.merge.assert_not_awaited()


async def test_changed_native_proof_after_acceptance_cannot_advance(stopped):
    h = stopped
    preview = await h.reconcile({"apply": False})
    await h.reconcile({"apply": True, "expected_snapshot": preview["snapshot"]})
    h.evidence.return_value[0]["completion_reconciliation"] = {"other": "evidence"}
    await h.tick()
    assert (await h.job()).state == "blocked"
    h.merge.assert_not_awaited()


async def test_reconciled_task_uses_normal_merge_then_deployment_recovery(stopped):
    h = stopped
    await h.auto()
    preview = await h.reconcile({"apply": False})
    await h.reconcile({"apply": True, "expected_snapshot": preview["snapshot"]})

    async def merge(**kw):
        assert await kw["claim"]({"state": "outcome_unknown"}, {"head_revision": "b" * 40})
        return await kw["record"]({"state": "merged", "head_revision": "b" * 40, "merge_commit": "c" * 40, "reason_codes": []}, after_attempt=True)

    h.merge.side_effect = merge
    await h.tick()
    assert (await h.job()).receipt["stage"] == "deployment", h.errors
    await h.tick()
    job = await h.job()
    assert job.state == "complete" and job.receipt["stage"] == "recovered", h.errors
    assert len(h.admitted) == 1 and job.receipt["task_id"] == TASK
    h.ci.assert_awaited_once()
    h.protected.assert_awaited_once()
    h.merge.assert_awaited_once()
    h.recovery.assert_awaited_once()
