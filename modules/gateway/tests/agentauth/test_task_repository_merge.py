"""Real GitHub rule evaluation and transport under retained repair authority."""

import base64
import hashlib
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
            plan=plan,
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


async def test_verified_publication_phase_uses_distinct_branch_and_same_merge_checks(harness):
    h = harness
    operation = "20000000-0000-4000-8000-000000000001"
    h.plan["publication_operation_id"] = operation
    h.plan["publication"]["publication_operation_id"] = operation
    h.data["pr"]["head"]["ref"] = task_publication_branch(TASK, operation)
    assert (await h.advance())["state"] == "merged"
    assert len(h.writes) == 1 and h.journal["evidence"]["head_revision"] == HEAD
    assert (await h.advance())["state"] == "merged"
    assert len(h.writes) == 1


@pytest.mark.parametrize(
    "second_workflow,expected",
    [("success", "merged"), ("pending", "waiting"), ("failure", "blocked"), ("missing", "waiting")],
)
async def test_native_merge_token_observes_both_applicable_workflows(harness, monkeypatch, second_workflow, expected):
    from src.agentauth.github_operation_service import installation_token
    from src.knowledge import github_app_service

    h = harness
    operation = "20000000-0000-4000-8000-000000000002"
    h.plan["publication_operation_id"] = operation
    h.plan["publication"]["publication_operation_id"] = operation
    branch = task_publication_branch(TASK, operation)
    h.data["pr"]["head"]["ref"] = branch
    h.data["rules"] = []
    h.data["checks"] = {"total_count": 0, "check_runs": []}
    h.data["files"] = [
        {"filename": "libs/python/adp-common/src/adp_platform_common/l5_contributions/assertions.py"},
        {"filename": "modules/insights/platform/evidence.tf"},
    ]
    h.data["pr"]["changed_files"] = len(h.data["files"])
    document = b"on: {pull_request: {paths: ['libs/python/adp-common/**', 'modules/insights/**']}}"
    blob_sha = hashlib.sha1(f"blob {len(document)}\0".encode() + document).hexdigest()
    workflows = [".github/workflows/devlake-poc.yml", ".github/workflows/insights-ci.yml"]
    h.data["workflows"] = [{"type": "file", "path": path, "sha": blob_sha} for path in workflows]
    h.data["workflow_blob"] = {"sha": blob_sha, "encoding": "base64", "content": base64.b64encode(document).decode()}
    runs = [
        {
            "id": index + 1,
            "head_sha": HEAD,
            "head_branch": branch,
            "path": path,
            "event": "pull_request",
            "pull_requests": [{"number": 12, "base": {"ref": "main"}, "head": {"sha": HEAD}}],
            "status": "completed",
            "conclusion": "success",
        }
        for index, path in enumerate(workflows)
    ]
    if second_workflow == "missing":
        runs.pop()
    elif second_workflow == "pending":
        runs[1].update(status="in_progress", conclusion=None)
    else:
        runs[1]["conclusion"] = second_workflow

    minted = []
    credentials = AsyncMock(return_value=(1234, "test-private-key"))

    async def mint(app_id, private_key, installation, *, repositories, permissions):
        assert (app_id, private_key, installation, repositories) == (1234, "test-private-key", 123, ["app"])
        minted.append(deepcopy(permissions))
        # Model the provider scope boundary beneath the real native mint helper.
        # App-level Actions access cannot widen an explicitly scoped token.
        h.data["workflow_runs"] = (
            {"total_count": len(runs), "workflow_runs": runs}
            if permissions.get("actions") == "read"
            else httpx.Response(403, json={"message": "Resource not accessible by integration"})
        )
        return "scoped-test-token", "2026-11-15T23:00:00Z"

    monkeypatch.setattr(merge, "installation_token", installation_token)
    monkeypatch.setattr(github_app_service, "resolve_tenant_app_credentials", credentials)
    monkeypatch.setattr(github_app_service, "mint_installation_token_with_expiry", mint)
    result = await h.advance()
    assert result["state"] == expected
    assert minted == [
        {
            "contents": "write",
            "pull_requests": "write",
            "checks": "read",
            "statuses": "read",
            "administration": "read",
            "metadata": "read",
            "actions": "read",
        }
    ]
    credentials.assert_awaited_once_with("tenant")
    workflow_reads = sum(path.endswith("/actions/runs") for _, path in h.reads)
    assert workflow_reads >= 1
    if expected == "merged":
        assert workflow_reads >= 2  # Initial inspection and immediate pre-effect recheck.
        assert len(h.writes) == 1
        assert (await h.advance())["state"] == "merged"
        assert len(h.writes) == 1
        assert minted[-1] == {"contents": "read", "pull_requests": "read", "metadata": "read"}
        assert sum(path.endswith("/actions/runs") for _, path in h.reads) == workflow_reads
    else:
        assert not h.writes and h.journal["attempted"] is False
        assert result["reason_codes"] == ["required_check_failed" if second_workflow == "failure" else "required_check_pending"]


async def test_unbound_publication_phase_cannot_change_merge_branch(harness):
    from src.agentauth.github_operations import OperationRefusedError

    h = harness
    h.plan["publication"]["publication_operation_id"] = "20000000-0000-4000-8000-000000000001"
    with pytest.raises(OperationRefusedError, match="phase differs"):
        await h.advance()
    assert not h.writes and not h.reads
    h.token.assert_not_awaited()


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


@pytest.mark.parametrize("late_change", [False, True])
async def test_amendment_frozen_base_is_required_at_both_fresh_merge_observations(harness, late_change):
    h = harness
    h.plan["amendment"] = {"base_revision": BASE}
    if late_change:
        count = 0

        async def move_base():
            nonlocal count
            count += 1
            if count == 3:
                h.data["pr"]["base"]["sha"] = "d" * 40

        h.authority.side_effect = move_base
    else:
        h.data["pr"]["base"]["sha"] = "d" * 40
    result = await h.advance()
    assert result["state"] == "blocked" and not h.writes and not h.journal["attempted"]


async def test_pre_effect_amendment_wait_keeps_specific_restart_reason(harness):
    h = harness
    h.authority.side_effect = HTTPException(409, detail={"code": "remediation_amendment_pending"})
    result = await h.advance()
    assert result["state"] == "blocked" and result["reason_codes"] == ["remediation_amendment_pending"]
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


async def test_ci_pending_preserves_same_task_and_does_not_merge(harness):
    harness.data["checks"]["check_runs"][0].update(status="in_progress", conclusion=None)
    result = await harness.advance()
    assert result["state"] == "waiting" and result["ci"]["state"] == "pending"
    assert harness.writes == [] and not harness.journal["attempted"]


async def test_passing_ci_completes_one_native_merge_for_the_repair_task(harness):
    result = await harness.advance()
    assert result["state"] == "merged" and result["ci"]["state"] == "passed"
    assert len(harness.writes) == 1


@pytest.mark.parametrize("failed", [False, True])
async def test_ci_repair_keeps_original_pr_and_exact_head_merge_rules(harness, failed):
    from tests.agentauth.test_task_repository_ci_repair import CHILD, repaired_publication

    h = harness
    h.plan["publication"]["url"] = "https://github.com/acme/app/pull/12"
    h.plan["publication"] = repaired_publication(h.plan["repository"], TASK, h.plan["publication"])
    h.plan["task_id"] = CHILD
    if failed:
        h.data["checks"]["check_runs"][0]["conclusion"] = "failure"
    result = await h.advance()
    assert result["state"] == ("blocked" if failed else "merged")
    assert len(h.writes) == (0 if failed else 1)
    assert h.plan["publication"]["number"] == 12
