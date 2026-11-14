"""Real GitHub rule evaluation and transport under retained repair authority."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.agentauth import task_repository_merge as merge
from src.agentauth.task_repository_publication import task_publication_branch
from tests.orchestration.test_merge_evidence import BASE, HEAD, provider_data, transport

TASK = "tsk_11111111-1111-4111-8111-111111111111"
MERGED = "c" * 40


@pytest.fixture
async def harness(monkeypatch):
    data, reads, writes = provider_data(), [], []
    data["pr"]["head"].update(ref=task_publication_branch(TASK), repo={"id": 42})
    plan = {
        "task_id": TASK,
        "repository": {
            "alias": "app",
            "binding": {
                "provider": "github",
                "repository": "acme/app",
                "repository_id": "42",
                "base_branch": "main",
                "connection_id": "installation:123",
                "remediation_auto_merge": True,
            },
        },
        "publication": {"number": 12, "head_revision": HEAD},
        "operation_key": "stable-key",
    }
    journal = {"attempted": False, "status": None}
    authority, read_authority = AsyncMock(), AsyncMock()
    source = AsyncMock(return_value=123)
    token = AsyncMock(return_value="scoped-test-token")
    monkeypatch.setattr(merge, "authorize_source_connection", source)
    monkeypatch.setattr(merge, "installation_token", token)
    reader = transport(data, reads)
    controls = {"timeout": False, "queued": False, "claim_wins": True}

    def respond(request):
        body = json.loads(request.content) if request.content else {}
        if request.method == "PUT" or body.get("query", "").startswith("mutation("):
            writes.append((request.method, request.url.path, body))
            assert journal["attempted"], "The durable claim must precede every provider effect"
            if request.method == "PUT":
                assert body == {"sha": HEAD, "merge_method": "squash"}
                data["pr"].update(merged=True, state="closed", merge_commit_sha=MERGED)
                if controls["timeout"]:
                    raise httpx.ReadTimeout("reply lost", request=request)
                return httpx.Response(200, json={"merged": True, "sha": MERGED})
            assert body["variables"]["input"] == {"pullRequestId": "PR_12", "expectedHeadOid": HEAD, "clientMutationId": "stable-key"}
            controls["queued"] = True
            return httpx.Response(200, json={"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "queue-1"}}}})
        if "mergeQueueEntry" in body.get("query", ""):
            return httpx.Response(
                200,
                json={
                    "data": {"node": {"headRefOid": HEAD, "mergeQueueEntry": {"id": "queue-1", "state": "QUEUED"} if controls["queued"] else None}}
                },
            )
        return reader.handle_request(request)

    async def claim(status, evidence):
        if journal["attempted"] or not controls["claim_wins"]:
            return False
        journal.update(attempted=True, status=deepcopy(status), evidence=deepcopy(evidence))
        return True

    async def record(status, *, after_attempt=False):
        if status is not None:
            journal["status"] = deepcopy(status)
        return deepcopy(journal["status"])

    async with httpx.AsyncClient(
        base_url="https://api.github.com", headers={"Authorization": "Bearer scoped-test-token"}, transport=httpx.MockTransport(respond)
    ) as client:

        async def advance(*, effect_fence=None):
            return await merge.advance(
                db=None,
                tenant="tenant",
                plan=plan,
                attempted=journal["attempted"],
                prior=journal["status"],
                authorize=authority,
                authorize_read=read_authority,
                claim=claim,
                record=record,
                provider_client=client,
                effect_fence=effect_fence,
            )

        yield SimpleNamespace(
            data=data,
            reads=reads,
            writes=writes,
            journal=journal,
            authority=authority,
            read_authority=read_authority,
            source=source,
            token=token,
            controls=controls,
            advance=advance,
        )


async def test_exact_validated_head_merges_once_and_replays_with_read_only_token(harness):
    h = harness
    result = await h.advance()
    assert result["state"] == "merged" and result["merge_commit"] == MERGED
    assert h.journal["evidence"]["head_revision"] == HEAD
    assert h.journal["evidence"]["base_revision"] == BASE and h.journal["evidence"]["evidence"]
    assert len(h.writes) == 1
    h.authority.side_effect = HTTPException(409)
    assert (await h.advance())["state"] == "merged"
    assert len(h.writes) == 1
    assert h.token.call_args.kwargs["permissions"] == {"contents": "read", "pull_requests": "read", "metadata": "read"}


async def test_timeout_reconciles_provider_success_without_a_second_write(harness):
    h = harness
    h.controls["timeout"] = True
    assert (await h.advance())["state"] == "outcome_unknown"
    assert (await h.advance())["merge_commit"] == MERGED
    assert len(h.writes) == 1


async def test_revoked_worker_lease_after_durable_claim_prevents_transport(harness):
    h = harness

    async def fence():
        assert h.journal["attempted"], "The effect fence must follow the committed claim"
        raise HTTPException(409, detail={"code": "remediation_continuation_lease_changed"})

    result = await h.advance(effect_fence=fence)
    assert result["state"] == "outcome_unknown" and not h.writes
    # The claim remains immutable even though this caller did not send. A
    # recovering worker cannot infer no effect and submit a replacement merge.
    assert (await h.advance())["state"] == "outcome_unknown" and not h.writes


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "fork",
        "branch",
        "base",
        "repository",
        "closed",
        "draft",
        "ci_failure",
        "ci_pending",
        "no_approval",
        "self_approval",
        "changes_requested",
        "rules_unavailable",
    ],
)
async def test_unproven_or_ineligible_pr_never_mutates_repository(harness, fault):
    h, data = harness, harness.data
    if fault == "head":
        data["pr"]["head"]["sha"] = "d" * 40
    if fault == "fork":
        data["pr"]["head"]["repo"]["id"] = 666
    if fault == "branch":
        data["pr"]["head"]["ref"] = "someone-elses-fix"
    if fault == "base":
        data["pr"]["base"]["ref"] = "release"
    if fault == "repository":
        data["pr"]["base"]["repo"]["id"] = 666
    if fault == "closed":
        data["pr"]["state"] = "closed"
    if fault == "draft":
        data["pr"]["draft"] = True
    if fault == "ci_failure":
        data["checks"]["check_runs"][0]["conclusion"] = "failure"
    if fault == "ci_pending":
        data["checks"]["check_runs"][0].update(status="in_progress", conclusion=None)
    if fault == "no_approval":
        data["reviews"] = []
    if fault == "self_approval":
        data["reviews"][0]["user"]["id"] = 1
    if fault == "changes_requested":
        data["reviews"][0]["state"] = "CHANGES_REQUESTED"
    if fault == "rules_unavailable":
        data["rules"] = httpx.Response(403, json={"message": "Forbidden"})
    result = await h.advance()
    assert result["state"] in {"blocked", "waiting"}
    assert result["reason_codes"] and not h.writes and not h.journal["attempted"]


async def test_authority_revoked_after_first_observation_prevents_merge(harness):
    h = harness
    h.authority.side_effect = [None, None, HTTPException(409, detail={"code": "revoked"})]
    assert (await h.advance())["state"] == "blocked"
    assert not h.writes and not h.journal["attempted"]


async def test_losing_concurrent_claim_preserves_winners_receipt(harness):
    h = harness
    h.controls["claim_wins"] = False
    h.journal["status"] = {"state": "outcome_unknown", "method": "squash"}
    assert await h.advance() == {"state": "outcome_unknown", "method": "squash"}
    assert not h.writes


async def test_ambiguous_attempt_never_reissues_merge(harness):
    h = harness
    h.journal.update(attempted=True, status={"state": "outcome_unknown", "method": "squash"})
    assert (await h.advance())["state"] == "outcome_unknown"
    assert not h.writes


async def test_required_merge_queue_is_retained_then_reconciled(harness):
    h = harness
    h.data["rules"].append({"type": "merge_queue", "parameters": {}})
    result = await h.advance()
    assert result["state"] == "queued" and result["queue_entry_id"] == "queue-1"
    assert (await h.advance())["state"] == "queued"
    h.data["pr"].update(merged=True, state="closed", merge_commit_sha=MERGED)
    assert (await h.advance())["state"] == "merged" and len(h.writes) == 1


async def test_queue_removal_does_not_automatically_enqueue_again(harness):
    h = harness
    h.journal.update(attempted=True, status={"state": "queued", "method": "queue"})
    result = await h.advance()
    assert result["reason_codes"] == ["merge_queue_removed"] and not h.writes


@pytest.mark.parametrize("change", ["head", "checks", "rules"])
async def test_rechecks_commit_checks_and_rules_immediately_before_effect(harness, change):
    h = harness
    calls = 0

    async def authority():
        nonlocal calls
        calls += 1
        if calls == 3:
            if change == "head":
                h.data["pr"]["head"]["sha"] = "d" * 40
            elif change == "checks":
                h.data["checks"]["check_runs"][0]["conclusion"] = "failure"
            else:
                h.data["rules"][1]["parameters"]["required_approving_review_count"] = 2

    h.authority.side_effect = authority
    result = await h.advance()
    assert result["state"] == "blocked" and not h.writes and not h.journal["attempted"]
