"""Prospective audit permits retained publication without admitting another Task."""

# ruff: noqa: F811

import copy
from datetime import UTC, datetime

import pytest
from botocore.exceptions import ClientError

from src.agentauth import task_publication_continuation as phase
from src.agentauth import task_publication_recovery as historical
from src.agentauth import task_publication_refusal_recovery as refusal
from src.agentauth.task_publication_audits import read_snapshot, select
from src.tasks.records import task_ops_partition
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_publication_continuation import retained  # noqa: F401
from tests.agentauth.test_task_publication_recovery import TASK, eligible, proof, recovery, stored, write  # noqa: F401

DIAGNOSTIC = {
    "stage": "ref_create",
    "category": "refused",
    "http_status": 403,
    "response": {
        "reason": "resource_not_accessible_by_integration",
        "request_id": "DE29:155762:4402EA4:DA9E63E:6AFA914D",
        "accepted_permissions": "contents=write;contents=write,workflows=write",
    },
}


def prospective_proof(basis):
    return {
        **proof(basis),
        "contract": refusal.CONTRACT,
        "mode": refusal.MODE,
        "classification": refusal.CLASSIFICATION,
        "sources": refusal.SOURCE_HASHES,
        "image_provenance": {"sources": refusal.SOURCE_HASHES, "manifest_sha256": "sha256:" + "b" * 64},
        "provider_http_status": 403,
        "diagnostic": copy.deepcopy(basis["publication"]["failure_diagnostic"]),
        "prior_git_objects": "may_exist",
        "publisher": {**proof(basis)["publisher"], "exception_type": "ProviderRequestError"},
    }


def configure(s):
    s.publication["failure_diagnostic"] = copy.deepcopy(DIAGNOSTIC)
    write(s, "publication")
    s.evidence.read.side_effect = prospective_proof
    return s


async def apply(s):
    preview = await refusal.reconcile_publication(**s.args)
    result = await refusal.reconcile_publication(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    return preview, result


@pytest.mark.asyncio
async def test_append_preserves_every_original_and_does_not_enable_successor(recovery):
    s = configure(recovery)
    before = stored(s)
    with pytest.raises(ValueError, match="historical unknown"):
        await historical.reconcile_publication(**s.args)
    preview, result = await apply(s)
    assert result["status"] == "complete" and result["task_resumed"] is False and result["tool_output_available"] is False
    assert preview["plan"]["proof"]["diagnostic"] == DIAGNOSTIC
    assert preview["plan"]["proof"]["replay_permitted"] is False and preview["plan"]["proof"]["no_effect_proven"] is False
    after = stored(s)
    audits = [row for row in after["requests"] if row.get("arrived_at") == refusal.AUDIT_KEY]
    assert len(audits) == 1
    after["requests"].remove(audits[0])
    assert after == before
    assert read_snapshot(s.repo, TASK) == result["snapshot"]
    assert not (await eligible(s))["allowed"]
    assert (await apply(s))[1]["snapshot"] == result["snapshot"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("stage", "pull_request_create"),
        ("category", "rate_limited"),
        ("http_status", 429),
        ("http_status", "403"),
        ("http_status", True),
        ("extra", "unexpected"),
        ("response", {}),
        ("response", {**DIAGNOSTIC["response"], "request_id": None}),
        ("response", {**DIAGNOSTIC["response"], "accepted_permissions": "secrets=write"}),
        ("response", {**DIAGNOSTIC["response"], "reason": "resource_not_accessible_by_personal_access_token"}),
    ],
)
@pytest.mark.asyncio
async def test_other_provider_outcomes_cannot_enter_contract(recovery, field, value):
    s = configure(recovery)
    s.publication["failure_diagnostic"][field] = value
    write(s, "publication")
    before = stored(s)
    with pytest.raises(ValueError):
        await refusal.reconcile_publication(**s.args)
    assert stored(s) == before


@pytest.mark.parametrize("fault", ["pending", "result", "active", "child", "queue", "grant", "accounting", "events", "validation", "extra_audit"])
@pytest.mark.asyncio
async def test_native_uncertainty_still_refuses_prospective_audit(recovery, fault):
    s = configure(recovery)
    if fault == "pending":
        s.publication["operation_status"] = "pending"
    elif fault == "result":
        s.publication["result"] = {}
    elif fault == "active":
        s.publication["deadline_at"] = "2099-01-01T00:00:00Z"
    elif fault == "child":
        s.task["child_exit"]["confirmed"] = False
    elif fault == "queue":
        s.task["queue_ack_status"] = "pending"
    elif fault == "grant":
        s.grant["execution_capacity_released"] = False
    elif fault == "accounting":
        s.model["usage_logged"] = False
    elif fault == "events":
        s.task["event_sequence"] += 1
    elif fault == "validation":
        s.job["phase"] = "running"
    elif fault == "extra_audit":
        s.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": historical.AUDIT_KEY}))
    for name in ("task", "publication", "model"):
        write(s, name)
    write(s, "grant", table="authority")
    write(s, "job", table="validation")
    before = stored(s)
    with pytest.raises(ValueError):
        await refusal.reconcile_publication(**s.args)
    assert stored(s) == before


@pytest.mark.asyncio
async def test_exact_publisher_deadline_and_fresh_snapshot(recovery):
    s = configure(recovery)
    context = historical._read(s.repo, TASK, "validation")
    with pytest.raises(ValueError, match="liveness"):
        refusal._basis(*context, now=historical.instant(s.publication["deadline_at"]))
    refusal._basis(*context, now=datetime(2026, 11, 16, tzinfo=UTC))
    preview = await refusal.reconcile_publication(**s.args)
    s.publication["failure_diagnostic"]["response"]["request_id"] = "ABCD:1:2:3:4"
    write(s, "publication")
    with pytest.raises(ValueError, match="snapshot changed"):
        await refusal.reconcile_publication(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert s.repo._get(task_ops_partition(TASK), refusal.AUDIT_KEY) is None


@pytest.mark.parametrize("fault", ["diagnostic", "result"])
@pytest.mark.asyncio
async def test_atomic_append_checks_original_diagnostic_and_absent_result(recovery, monkeypatch, fault):
    s = configure(recovery)
    preview = await refusal.reconcile_publication(**s.args)
    original = s.client.transact_write_items

    def changed(**kwargs):
        if fault == "diagnostic":
            s.publication["failure_diagnostic"]["response"]["request_id"] = "ABCD:1:2:3:4"
        else:
            s.publication["result"] = {"unexpected": True}
        write(s, "publication")
        return original(**kwargs)

    monkeypatch.setattr(s.client, "transact_write_items", changed)
    with pytest.raises(ClientError, match="TransactionCanceledException"):
        await refusal.reconcile_publication(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert s.repo._get(task_ops_partition(TASK), refusal.AUDIT_KEY) is None


@pytest.mark.asyncio
async def test_prospective_audit_reuses_checks_without_task_or_validation_writes(retained):
    s = retained
    s.state.client.delete_item(TableName="requests", Key=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": historical.AUDIT_KEY}))
    configure(s.state)
    _, audit = await apply(s.state)
    s.args["audit_snapshot"] = audit["snapshot"]
    before = stored(s.state)
    plan = phase.prepare(s.state.repo, **s.args)
    assert plan["manifest"] == s.manifest and plan["audit_snapshot"] == audit["snapshot"]
    assert plan["validation_receipts"][0]["tree"] == s.result["tree"]
    assert plan["validation_receipts"][0]["commit"] == s.result["commit"]
    assert stored(s.state) == before and not (await eligible(s.state))["allowed"]
    s.artifacts.contents[s.state.intent["artifact_id"]] += b" "
    with pytest.raises((ValueError, TaskStoreError)):
        phase.prepare(s.state.repo, **s.args)


@pytest.mark.parametrize("fault", ["duplicate", "key_contract", "unknown"])
@pytest.mark.asyncio
async def test_audit_selector_refuses_ambiguous_contracts(recovery, fault):
    s = configure(recovery)
    await apply(s)
    audit = s.repo._get(task_ops_partition(TASK), refusal.AUDIT_KEY)
    rows = [audit]
    if fault == "duplicate":
        rows.append({**audit, "arrived_at": historical.AUDIT_KEY})
    elif fault == "key_contract":
        audit["plan"]["basis"]["contract"] = historical.CONTRACT
    else:
        audit["arrived_at"] = "PUBLICATION_RECOVERY#unknown"
    with pytest.raises(ValueError):
        select(rows)
