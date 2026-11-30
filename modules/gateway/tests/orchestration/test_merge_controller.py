"""Real PostgreSQL, protected grants, R1 artifact reload and expected-head HTTP effects."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from src.agentauth.artifact_keys import artifact_prefix
from src.orchestration.execution_runner import RunnerConfig, run_execution_runner
from src.orchestration.execution_state import PhaseAdvance
from src.orchestration.execution_store import advance_execution, load_execution
from src.orchestration.merge_controller import MERGE_KIND, PHASES, MergeController, MergeReceipt, MergeServices, bounded_receipt_summary
from src.orchestration.merge_provider import MergeProvider
from src.orchestration.models import OrchestrationAction, OrchestrationNode, OrchestrationPullRequestBinding
from src.orchestration.review_evidence import record_review_evidence, validate_review_result
from tests.orchestration.test_merge_evidence import provider_data, unavailable_rules_data
from tests.orchestration.test_review_cycle import cycle, pg_server, pg_url, state, store  # noqa: F401
from tests.orchestration.test_review_cycle import tick as review_tick
from tests.orchestration.test_review_evidence import APPROVE, _all_refs


@pytest.fixture
async def merge(cycle, monkeypatch, request):  # noqa: F811
    async with prepared_merge(
        cycle,
        monkeypatch,
        reviewer_owned=getattr(request, "param", {}).get("reviewer_owned", False),
        engine_review=getattr(request, "param", {}).get("engine_review", False),
    ) as ctx:
        yield ctx


@asynccontextmanager
async def prepared_merge(ctx, monkeypatch, *, merge_sha="c" * 40, reviewer_owned=False, engine_review=False):
    result = await review_tick(ctx)
    assert result.effects_succeeded == 1, ((await state(ctx))[0].block_detail, result)
    if "run_report" not in ctx.calls[-1] and not reviewer_owned:
        from tests.orchestration.test_review_cycle import legacy_delivery

        await legacy_delivery(ctx)
    execution, claim, node, actions = await state(ctx)
    reviewer = claim.active_run_id
    await ctx.finish(reviewer)
    doc = json.loads(json.dumps(deepcopy(APPROVE)).replace(APPROVE["subject"]["reviewed_head_sha"], ctx.head))
    doc["scope"].update(org_id=node.org_id, flow_id=node.flow_id, node_id=node.id, execution_id=execution.id, cycle=ctx.identity.cycle)
    doc["authority"].update(
        accepted_plan_version=ctx.identity.accepted_plan_version, claim_id=ctx.identity.claim_id, claim_generation=ctx.identity.claim_generation
    )
    doc["repository"].update(repo=ctx.binding.repo, provider_repository_id=ctx.binding.provider_repository_id)
    doc["subject"].update(pr_number=ctx.binding.pr_number, provider_pr_node_id=ctx.binding.provider_pr_node_id, reviewed_head_sha=ctx.head)
    doc["lineage"].update(author_run_id=ctx.root, reviewer_run_id=reviewer)
    doc["observed_at"] = datetime.now(UTC).isoformat()
    comments = []
    if engine_review:
        from src.orchestration.review_evidence import _contract_models

        text = _contract_models().github_engine_review_body(
            repository_id=ctx.binding.provider_repository_id,
            pr_node_id=ctx.binding.provider_pr_node_id,
            pr_number=ctx.binding.pr_number,
            reviewer_run_id=reviewer,
            head_sha=ctx.head,
            verdict="approve",
            body="Verified implementation.",
        )
        doc["publication"] = {
            "outcome": "engine-recorded",
            "published_head_sha": ctx.head,
            "reference": f"github-comment:{ctx.binding.pr_number}:19",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        comments = [
            {
                "id": 19,
                "body": text,
                "updated_at": doc["observed_at"],
                "user": {"id": 1, "type": "Bot", "login": "shared-app[bot]"},
                "performed_via_github_app": {"id": 12},
            }
        ]
    payload = json.dumps(doc).encode()
    digest = hashlib.sha256(payload).hexdigest()
    prefix = artifact_prefix(SimpleNamespace(tenant_id=node.org_id, invocation_id=reviewer, current_attempt=1))
    key = f"{prefix}review-result/{digest}.json"
    reference = f"s3://review-test/{key}#sha256={digest}"
    objects = {key: payload}

    def get_object(**kwargs):
        assert kwargs["Bucket"] == "review-test"
        return {"Body": io.BytesIO(objects[kwargs["Key"]]), "ContentType": "application/json"}

    monkeypatch.setenv("AGENT_RUN_LOGS_BUCKET", "review-test")
    async with ctx.factory() as db:
        binding = await db.get(OrchestrationPullRequestBinding, ctx.binding.id)
        evidence = validate_review_result(
            doc,
            identity=ctx.identity,
            binding=binding,
            flow_id=node.flow_id,
            author_run_id=ctx.root,
            reviewer_run_id=reviewer,
            execution_id=execution.id,
            actual_head_sha=ctx.head,
            trusted_artifact_refs=_all_refs(doc),
        )
        recorded = await record_review_evidence(db, identity=ctx.identity, evidence=replace(evidence, artifact_ref=reference))
        assert recorded.kind.value == "applied", recorded
        await db.commit()
    await review_tick(ctx)
    assert (await state(ctx))[0].phase == "merge_ready"
    data = provider_data()
    data["pr"].update(number=ctx.binding.pr_number, node_id=ctx.binding.provider_pr_node_id, merged=False, merged_at=None)
    data["pr"]["head"].update(sha=ctx.head, ref="agent/issue-43", repo={"id": ctx.binding.provider_repository_id, "full_name": ctx.binding.repo})
    data["pr"]["base"].update(sha="b" * 40, ref="main", repo={"id": ctx.binding.provider_repository_id, "full_name": ctx.binding.repo})
    data["repository"].update(id=ctx.binding.provider_repository_id, full_name=ctx.binding.repo)
    data["branch"]["commit"]["sha"] = "b" * 40
    data["checks"]["check_runs"][0]["head_sha"] = ctx.head
    data["reviews"][0]["commit_id"] = ctx.head
    data["graphql"]["data"]["repository"].update(databaseId=ctx.binding.provider_repository_id)
    data["graphql"]["data"]["repository"]["pullRequest"].update(
        id=ctx.binding.provider_pr_node_id,
        headRefOid=ctx.head,
        baseRefOid="b" * 40,
        merged=False,
        mergeQueueEntry=None,
        author={"login": "developer"},
        commits={"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        reviews={
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {"author": {"login": "reviewer"}, "state": "APPROVED", "submittedAt": datetime.now(UTC).isoformat(), "commit": {"oid": ctx.head}}
            ],
        },
    )
    calls, mutations = [], []
    ctx.remote, ctx.mutations, ctx.http_calls = data, mutations, calls
    data["comments"] = comments
    if engine_review:
        data["pr"]["user"].update(type="Bot")
        data["reviews"] = []
        data["rules"][1]["parameters"]["required_approving_review_count"] = 0
        data["graphql"]["data"]["repository"]["pullRequest"].update(
            author={"login": "shared-app[bot]"},
            reviewDecision=None,
            reviews={"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        )
    ctx.timeout_after_merge = False
    ctx.unavailable = False
    ctx.conflict = False

    def merge_remote():
        data["pr"].update(merged=True, state="closed", merge_commit_sha=merge_sha, merged_at=datetime.now(UTC).isoformat())
        data["graphql"]["data"]["repository"]["pullRequest"].update(
            merged=True, mergeQueueEntry=None, mergedAt=data["pr"]["merged_at"], mergeCommit={"oid": merge_sha}
        )

    ctx.merge_remote = merge_remote

    async def respond(request):
        assert request.headers["Authorization"] == "Bearer scoped-test-token"
        calls.append((request.method, request.url.path))
        if ctx.unavailable:
            raise httpx.ReadTimeout("test outage")
        path = request.url.path
        if path.endswith("/merge"):
            if getattr(ctx, "on_mutation", None):
                await ctx.on_mutation()
            mutations.append(json.loads(request.content))
            assert json.loads(request.content)["sha"] == ctx.head
            if ctx.conflict:
                return httpx.Response(409, json={"message": "merge conflict"})
            merge_remote()
            if ctx.timeout_after_merge:
                raise httpx.ReadTimeout("response lost after merge")
            return httpx.Response(200, json={"merged": True, "sha": merge_sha})
        if path.endswith("/comments"):
            return httpx.Response(200, json=data["comments"])
        if path == "/graphql":
            body = json.loads(request.content)
            if "rulesets(first:100,includeParents:true)" in body["query"] and "capability" in data:
                return httpx.Response(200, json=data["capability"])
            if body["query"].startswith("mutation"):
                mutations.append(body)
                assert body["variables"]["input"]["expectedHeadOid"] == ctx.head
                data["graphql"]["data"]["repository"]["pullRequest"]["mergeQueueEntry"] = {"id": "MQ_one"}
                return httpx.Response(200, json={"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "MQ_one"}}}})
            return httpx.Response(200, json=data["graphql"])
        if path.endswith("/rules/branches/main"):
            key = "rules"
        elif path.endswith("/protection"):
            key = "protection"
        elif path.endswith("/branches/main"):
            key = "branch"
        elif path.endswith("/check-runs"):
            key = "checks"
        elif path.endswith("/files"):
            key = "files"
        elif path.endswith("/contents/.github/workflows"):
            key = "workflows"
        elif path.endswith("/statuses"):
            key = "statuses"
        elif path.endswith("/reviews"):
            key = "reviews"
        elif path.endswith(f"/pulls/{ctx.binding.pr_number}"):
            key = "pr"
        elif path == f"/repos/{ctx.binding.repo}":
            key = "repository"
        else:
            pytest.fail(f"Unexpected request {request.method} {path}")
        if data[key] is None:
            # GitHub's absent branch-protection response is JSON. HTTPX's
            # json=None emits an empty body, which is incomplete provider proof.
            return httpx.Response(404, json={"message": "Not Found", "status": "404"})
        return data[key] if isinstance(data[key], httpx.Response) else httpx.Response(200, json=data[key])

    credentials = AsyncMock(return_value=(12 if engine_review else "app", "test-key"))
    mint = AsyncMock(return_value=("scoped-test-token", (datetime.now(UTC) + timedelta(hours=1)).isoformat()))
    monkeypatch.setattr("src.knowledge.github_app_service.resolve_tenant_app_credentials", credentials)
    monkeypatch.setattr("src.knowledge.github_app_service.mint_installation_token_with_expiry", mint)
    monkeypatch.setattr("src.orchestration.merge_provider.resolve_tenant_app_credentials", credentials)
    monkeypatch.setattr("src.orchestration.merge_provider.mint_installation_token_with_expiry", mint)
    monkeypatch.setattr("src.orchestration.dispatch_pass.resolve_installation_id", AsyncMock(return_value=42))
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(respond)) as client:
        if engine_review:
            client_type = httpx.AsyncClient
            monkeypatch.setattr(
                "src.orchestration.github_review_publication.httpx.AsyncClient",
                lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw),
            )
        ctx.merge_services = MergeServices(
            ctx.factory, authority=ctx.service, provider=MergeProvider(client=client), storage=SimpleNamespace(get_object=get_object)
        )
        ctx.objects, ctx.artifact_key, ctx.mint = objects, key, mint
        yield ctx


async def tick(ctx, checkpoint=None):
    async with ctx.factory() as db:
        record = (await load_execution(db, identity=ctx.identity)).record
        await advance_execution(
            db,
            identity=ctx.identity,
            advance=PhaseAdvance(
                phase=record.phase,
                status=record.status,
                expected_revision=record.revision,
                next_check_at=datetime.now(UTC),
            ),
        )
        await db.commit()
    return await run_execution_runner(
        ctx.factory,
        handlers=dict.fromkeys(PHASES, MergeController(ctx.factory, ctx.merge_services)),
        config=RunnerConfig(enabled=True, max_attempts=8, io_timeout_seconds=10),
        notifier=AsyncMock(return_value="test-notice"),
        checkpoint=checkpoint,
    )


async def merge_actions(ctx):
    async with ctx.factory() as db:
        return list((await db.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == MERGE_KIND))).all())


async def test_read_only_repository_projection_merges_and_completes(merge):
    for key in ("allow_merge_commit", "allow_squash_merge", "allow_rebase_merge"):
        del merge.remote["repository"][key]
    await test_engine_expected_head_merge_then_verified_code_completion(merge, True, False)


@pytest.mark.parametrize("merge", [{"engine_review": True}], indirect=True)
async def test_durable_shared_app_review_merges_without_inventing_github_approval(merge):
    first = await tick(merge)
    assert first.effects_succeeded == 1, (await state(merge))[0].block_detail
    assert len(merge.mutations) == 1
    await tick(merge)
    assert (await state(merge))[2].state == "passed"
    assert merge.remote["reviews"] == []
    assert merge.remote["graphql"]["data"]["repository"]["pullRequest"]["reviewDecision"] is None


@pytest.mark.parametrize("merge", [{"engine_review": True}], indirect=True)
async def test_already_merged_shared_app_review_uses_existing_post_merge_verification(merge):
    merge.merge_remote()
    await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "passed", execution.block_detail
    assert merge.mutations == []
    receipt = MergeReceipt.model_validate((await merge_actions(merge))[0].detail["merge_receipt"])
    assert receipt.verification_kind == "post_merge_verification" and receipt.adopted
    assert receipt.method == "external"


@pytest.mark.parametrize("merge", [{"engine_review": True}], indirect=True)
@pytest.mark.parametrize("already_merged", [False, True])
@pytest.mark.parametrize("defect", ["approval", "codeowner", "last_push", "changes", "failed_ci", "missing_ci", "rules", "withdrawn"])
async def test_shared_app_engine_verdict_never_waives_native_rules_or_withdrawal(merge, defect, already_merged):
    requirements = merge.remote["rules"][1]["parameters"]
    if defect == "approval":
        requirements["required_approving_review_count"] = 1
    elif defect == "codeowner":
        requirements["require_code_owner_review"] = True
    elif defect == "last_push":
        requirements["require_last_push_approval"] = True
    elif defect == "changes":
        merge.remote["reviews"] = [
            {"id": 99, "state": "CHANGES_REQUESTED", "commit_id": merge.head, "user": {"id": 2}, "submitted_at": datetime.now(UTC).isoformat()}
        ]
    elif defect == "failed_ci":
        merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
    elif defect == "missing_ci":
        merge.remote["checks"] = {"total_count": 0, "check_runs": []}
    elif defect == "rules":
        merge.remote["rules"] = httpx.Response(403, json={"message": "Resource not accessible by integration"})
    else:
        merge.remote["comments"][0]["body"] = "## agent-codex-reviewer — REQUEST CHANGES\nWithdrawn."
    if already_merged:
        merge.merge_remote()
    await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "running" and execution.phase != "concluded", execution.block_detail
    if defect == "failed_ci" and not already_merged:
        assert execution.phase == "repairing"  # existing bounded repair, never merge
    else:
        assert execution.status == "blocked", execution.block_detail
    assert merge.mutations == []


@pytest.mark.parametrize("saved_base_is_behind", [False, True])
@pytest.mark.parametrize("rest_rules_available", [False, True])
async def test_engine_expected_head_merge_then_verified_code_completion(merge, saved_base_is_behind, rest_rules_available):
    ctx = merge
    if not rest_rules_available:
        unavailable = unavailable_rules_data()
        ctx.remote.update(rules=unavailable["rules"], capability=unavailable["capability"])
        ctx.remote["capability"]["data"]["repository"]["databaseId"] = ctx.binding.provider_repository_id
    if saved_base_is_behind:
        ctx.remote["pr"]["base"]["sha"] = "d" * 40
        ctx.remote["graphql"]["data"]["repository"]["pullRequest"]["baseRefOid"] = "d" * 40
    first = await tick(ctx)
    assert first.effects_succeeded == 1, (first, [(row.detail or {}).get("observation") for row in await merge_actions(ctx)])
    assert (await state(ctx))[2].state == "running"
    assert len(ctx.mutations) == 1
    second = await tick(ctx)
    execution, claim, node, _ = await state(ctx)
    assert node.state == "passed", second
    assert execution.phase == "concluded" and execution.status == "concluded"
    assert claim.state == "held" and claim.generation == 5
    receipt = MergeReceipt.model_validate((await merge_actions(ctx))[0].detail["merge_receipt"])
    assert receipt.merge_sha == "c" * 40 and not receipt.adopted
    assert receipt.reviewed_base_sha == "b" * 40
    assert receipt.reviewed_head_sha == ctx.head and receipt.review_ref.startswith("s3://review-test/")
    assert bounded_receipt_summary({"merge_receipt": receipt.model_dump(mode="json")})["merge_sha"] == receipt.merge_sha
    from src.orchestration.story_acceptance import current_story_acceptance

    async with ctx.factory() as db:
        # The recent execution panel only retains 20 actions. Acceptance must
        # survive even when unrelated observations fill that window.
        for index in range(25):
            db.add(
                OrchestrationAction(
                    org_id=node.org_id,
                    execution_id=execution.id,
                    operation_key=f"later-observation:{index}",
                    kind="engine_validation",
                    status="succeeded",
                    attempt=1,
                    detail={},
                )
            )
        await db.flush()
        records = await current_story_acceptance(db, org_id=node.org_id, executions={node.id: execution})
        assert records[execution.id].code_only
        assert records[execution.id].completed_at is not None
        assert records[execution.id].deployment_verified_at is None
        assert await current_story_acceptance(db, org_id="other-tenant", executions={node.id: execution}) == {}
        await db.commit()
    await tick(ctx)
    assert len(ctx.mutations) == 1
    assert any(call.kwargs["permissions"].get("contents") == "write" for call in ctx.mint.await_args_list)
    assert all(call.kwargs["repositories"] == ["repo"] for call in ctx.mint.await_args_list)


async def test_timeout_after_merge_reconciles_without_second_effect(merge):
    merge.timeout_after_merge = True
    first = await tick(merge)
    assert first.effects_uncertain == 1, first
    second = await tick(merge)
    assert (await state(merge))[2].state == "passed", second
    assert len(merge.mutations) == 1


async def test_queue_admission_waits_for_actual_merge(merge):
    merge.remote["rules"].append({"type": "merge_queue", "parameters": {}})
    first = await tick(merge)
    assert first.effects_succeeded == 1, first
    await tick(merge)
    assert (await state(merge))[2].state == "running"
    assert len(merge.mutations) == 1
    merge.merge_remote()
    await tick(merge)
    assert (await state(merge))[2].state == "passed"
    assert len(merge.mutations) == 1


async def test_external_review_and_ci_reads_share_observation_window(merge, monkeypatch):
    import asyncio

    from src.orchestration.merge_evidence import GitHubEvidenceSource, GitHubMergeObserver

    review_started, ci_started = asyncio.Event(), asyncio.Event()
    original_review = GitHubEvidenceSource.bound_pull_request
    original_ci = GitHubMergeObserver.observe

    async def review(self, **kwargs):
        review_started.set()
        await asyncio.wait_for(ci_started.wait(), timeout=2)
        return await original_review(self, **kwargs)

    async def ci(self, binding):
        ci_started.set()
        await asyncio.wait_for(review_started.wait(), timeout=2)
        return await original_ci(self, binding)

    monkeypatch.setattr(GitHubEvidenceSource, "bound_pull_request", review)
    monkeypatch.setattr(GitHubMergeObserver, "observe", ci)
    merge.merge_remote()
    result = await tick(merge)
    assert (await state(merge))[2].state == "passed", result
    assert merge.mutations == []


async def test_external_merge_completes_with_current_verified_evidence_without_mutation(merge):
    merge.merge_remote()
    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "passed", result
    assert execution.phase == "concluded"
    assert merge.mutations == []
    actions = await merge_actions(merge)
    assert len(actions) == 1 and actions[0].status == "succeeded"
    receipt = MergeReceipt.model_validate(actions[0].detail["merge_receipt"])
    assert receipt.verification_kind == "post_merge_verification"
    assert receipt.adopted and receipt.method == "external" and receipt.reviewed_base_sha is None
    assert receipt.merged_at <= receipt.eligibility_observed_at <= receipt.observed_at
    assert actions[0].detail["merge_mutation_performed"] is False
    assert (
        receipt.eligibility_digest
        == hashlib.sha256(json.dumps(actions[0].detail["post_merge_verification"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    assert all("write" not in call.kwargs.get("permissions", {}).values() for call in merge.mint.call_args_list)
    for change in (
        {"verification_kind": "pre_merge_authorization"},
        {"adopted": False},
        {"method": "squash"},
        {"reviewed_base_sha": "b" * 40},
        {"eligibility_observed_at": receipt.merged_at - timedelta(seconds=1)},
    ):
        with pytest.raises(ValueError):
            MergeReceipt.model_validate({**receipt.model_dump(), **change})
    from src.agentauth.bootstrap import BootstrapRefusedError
    from src.orchestration.deployment_authority import load_delivery_merge

    async with merge.factory() as db:
        with pytest.raises(BootstrapRefusedError, match="delivery execution unavailable"):
            await load_delivery_merge(db, identity=merge.identity, node=node)
        _, _, delivery_receipt = await load_delivery_merge(db, identity=merge.identity, node=node, allow_concluded=True)
        assert delivery_receipt == receipt


@pytest.mark.parametrize("rest_rules_available", [False, True])
async def test_merged_pr_without_required_or_applicable_checks_completes(merge, rest_rules_available):
    merge.remote["rules"] = []
    if not rest_rules_available:
        unavailable = unavailable_rules_data()
        merge.remote.update(rules=unavailable["rules"], capability=unavailable["capability"])
        merge.remote["capability"]["data"]["repository"]["databaseId"] = merge.binding.provider_repository_id
    merge.remote["checks"] = {"total_count": 0, "check_runs": []}
    record = merge.remote["graphql"]["data"]["repository"]["pullRequest"]
    record["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    merge.merge_remote()

    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "passed", (result, execution.block_detail)
    assert merge.mutations == []
    actions = await merge_actions(merge)
    verification = actions[0].detail["post_merge_verification"]
    assert verification["checks_state"] == "NOT_REQUIRED"
    assert verification["check_requirements"]["complete"] is True
    assert verification["checks"] == []
    assert verification["check_sources"]
    await tick(merge)
    assert len(await merge_actions(merge)) == 1


@pytest.mark.parametrize("defect", ["missing", "pending", "failed", "wrong_app", "rules_unavailable", "check_head_changed"])
async def test_merged_pr_successful_rollup_cannot_hide_unmet_check_policy(merge, defect):
    # The legacy aggregate is green in every case; canonical requirements and
    # current-head provider evidence must still prevent completion.
    check = merge.remote["checks"]["check_runs"][0]
    if defect == "missing":
        merge.remote["checks"] = {"total_count": 0, "check_runs": []}
    elif defect == "pending":
        check.update(status="in_progress", conclusion=None)
    elif defect == "failed":
        check["conclusion"] = "failure"
    elif defect == "wrong_app":
        check["app"]["id"] = 99
    elif defect == "rules_unavailable":
        merge.remote["rules"] = httpx.Response(403, json={"message": "Resource not accessible by integration"})
    elif defect == "check_head_changed":
        check["head_sha"] = "e" * 40
    merge.merge_remote()

    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "running" and execution.phase == "merge_ready", result
    assert merge.mutations == []
    assert not await merge_actions(merge)


async def test_external_merge_with_running_checks_waits_instead_of_blocking_then_completes(merge):
    """A controller that merges before current-head CI finishes leaves nothing for a human to do (#6850 flow, PR #7359)."""
    check = merge.remote["checks"]["check_runs"][0]
    check.update(status="in_progress", conclusion=None)
    merge.merge_remote()

    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "running" and execution.phase == "merge_ready", result
    assert execution.status != "blocked" and execution.block_code is None and execution.block_detail is None
    assert execution.progress_note and "waiting for the merged head" in execution.progress_note
    assert check["name"] in execution.progress_note
    assert execution.next_check_at is not None
    assert merge.mutations == [] and not await merge_actions(merge)

    check.update(status="completed", conclusion="success")
    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "passed", (result, execution.block_detail)
    assert MergeReceipt.model_validate((await merge_actions(merge))[0].detail["merge_receipt"]).verification_kind == "post_merge_verification"


@pytest.mark.parametrize("defect", ["failed", "missing"])
async def test_external_merge_with_failed_or_missing_checks_still_blocks_with_an_owner(merge, defect):
    if defect == "failed":
        merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
    else:
        merge.remote["checks"] = {"total_count": 0, "check_runs": []}
    merge.merge_remote()

    result = await tick(merge)
    execution, _, node, _ = await state(merge)
    assert node.state == "running" and execution.phase == "merge_ready", result
    assert execution.status == "blocked" and execution.block_detail == "merged_pr_checks_not_successful"
    assert execution.block_owner == "orchestration-owner"
    assert "failed or is missing" in (execution.block_required_input or "")


@pytest.mark.parametrize("defect", ["checks", "review", "stale_review", "head", "repository", "merge_sha", "review_artifact", "timestamp"])
async def test_external_merge_requires_real_matching_review_checks_and_provider_evidence(merge, defect):
    merge.merge_remote()
    record = merge.remote["graphql"]["data"]["repository"]["pullRequest"]
    if defect == "checks":
        record["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
    elif defect == "review":
        record["reviewDecision"] = "CHANGES_REQUESTED"
    elif defect == "stale_review":
        record["reviews"]["nodes"][0]["commit"]["oid"] = "e" * 40
    elif defect == "head":
        merge.remote["pr"]["head"]["sha"] = record["headRefOid"] = "e" * 40
    elif defect == "repository":
        merge.remote["graphql"]["data"]["repository"]["databaseId"] = 999
    elif defect == "merge_sha":
        record["mergeCommit"]["oid"] = "e" * 40
    elif defect == "timestamp":
        record["mergedAt"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    else:
        merge.objects[merge.artifact_key] = b"{}"
    result = await tick(merge)
    assert (await state(merge))[2].state == "running", result
    assert merge.mutations == []
    assert not await merge_actions(merge)


async def test_review_after_external_merge_is_recorded_as_post_merge_verification(merge):
    merge.merge_remote()
    earlier = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    merge.remote["pr"]["merged_at"] = earlier
    merge.remote["graphql"]["data"]["repository"]["pullRequest"]["mergedAt"] = earlier
    result = await tick(merge)
    assert (await state(merge))[2].state == "passed", result
    receipt = MergeReceipt.model_validate((await merge_actions(merge))[0].detail["merge_receipt"])
    assert receipt.merged_at < receipt.eligibility_observed_at and receipt.verification_kind == "post_merge_verification"


async def test_failed_ci_returns_to_codex_repair_without_developer_handoff(merge):
    merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
    result = await tick(merge)
    assert (await state(merge))[0].phase == "repairing", result
    assert merge.mutations == []
    result = await review_tick(merge)
    assert result.effects_succeeded == 1, result
    assert merge.calls[-1]["persona"] == "agent-codex-reviewer"
    finding = merge.calls[-1]["review_cycle_input"]["findings"][0]["summary"]
    assert "CI checks" in finding and "test: failure" in finding


async def test_head_change_returns_to_review_without_merge(merge):
    merge.remote["pr"]["head"]["sha"] = "d" * 40
    merge.remote["graphql"]["data"]["repository"]["pullRequest"]["headRefOid"] = "d" * 40
    result = await tick(merge)
    assert (await state(merge))[0].phase == "awaiting_review", result
    assert merge.mutations == []


async def replace_implementation(ctx, monkeypatch, *, same_head):
    from src.orchestration.pr_bindings import PullRequestIdentity, RegistrationTarget, register_binding
    from src.orchestration.state import ActorKind

    previous = ctx.binding
    ctx.head = ctx.head if same_head else "d" * 40
    pr = PullRequestIdentity(previous.provider_repository_id, "PR_replacement", previous.repo, 78, ctx.head)
    async with ctx.factory() as db:
        target = RegistrationTarget(
            org_id=previous.org_id,
            flow_id=previous.flow_id,
            node_id=previous.node_id,
            attempt=previous.attempt,
            run_id=previous.run_id,
            repo=previous.repo,
            issue=43,
            installation_id=previous.installation_id,
            provider_repository_id=previous.provider_repository_id,
            accepted_scope=previous.accepted_scope,
        )
        ctx.binding, created = await register_binding(
            db,
            target=target,
            pr=pr,
            actor_id="human",
            actor_kind=ActorKind.HUMAN,
            recovery_reason="Corrective PR retains the original accepted implementation.",
            replaces_reason="Original merged PR cannot incorporate the required CI correction.",
        )
        assert created
        await db.commit()
    monkeypatch.setattr("src.orchestration.pr_identity.resolve_pr_identity", AsyncMock(return_value=pr))
    ctx.remote["pr"].update(number=78, node_id=pr.provider_pr_node_id)
    ctx.remote["pr"]["head"]["sha"] = ctx.head
    ctx.remote["graphql"]["data"]["repository"]["pullRequest"].update(id=pr.provider_pr_node_id, headRefOid=ctx.head)
    return previous.id


@pytest.mark.parametrize("same_head", [False, True])
@pytest.mark.parametrize("merge", [{"reviewer_owned": False}, {"reviewer_owned": True}], indirect=True)
async def test_authorized_replacement_gets_new_review_and_preserves_history(merge, monkeypatch, same_head):
    before, claim_before, node_before, actions_before = await state(merge)
    old_evidence = {row.id: row.detail for row in actions_before if row.kind == "review_evidence"}
    previous_id = await replace_implementation(merge, monkeypatch, same_head=same_head)
    await tick(merge)
    current = (await state(merge))[0]
    assert current.phase == "awaiting_review"
    assert current.attempts == before.attempts
    result = await review_tick(merge)
    assert result.effects_succeeded == 1, (result, (await state(merge))[0].block_detail)
    current, claim, node, actions = await state(merge)
    assert merge.calls[-1]["review_cycle_input"]["pr_number"] == 78
    assert merge.calls[-1]["review_cycle_input"]["head_sha"] == merge.head
    assert current.attempts == before.attempts + 1
    assert (claim.id, claim.generation, node.attempts) == (claim_before.id, claim_before.generation, node_before.attempts)
    assert {row.id: row.detail for row in actions if row.id in old_evidence} == old_evidence
    assert merge.mutations == []
    async with merge.factory() as db:
        original = await db.get(OrchestrationPullRequestBinding, previous_id)
        assert original.state == "superseded" and original.superseded_reason


async def test_replacement_does_not_dispatch_over_live_reviewer(merge, monkeypatch):
    _, claim, _, _ = await state(merge)
    raw = merge.service.writer.store._read(f"TENANT#{merge.node.org_id}", f"EXEC#{claim.active_run_id}")
    raw["status"] = {"S": "running"}
    raw.pop("terminal_outcome", None)
    merge.service.writer.store.client.put_item(TableName=merge.service.writer.store.table, Item=raw)
    await replace_implementation(merge, monkeypatch, same_head=True)
    calls_before = len(merge.calls)
    await tick(merge)
    assert (await state(merge))[0].phase == "merge_ready"
    assert len(merge.calls) == calls_before and merge.mutations == []


@pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True)
@pytest.mark.parametrize("cycle", [{"max_attempts": 1}, {"max_attempts": 3}], indirect=True)
@pytest.mark.parametrize("outcome", ["complete", "failed"])
async def test_finished_reviewer_delivery_retry_preserves_claim_and_allowance(merge, outcome):
    before, old_claim, old_node, old_actions = await state(merge)
    raw = merge.store._read(f"TENANT#{old_node.org_id}", f"EXEC#{old_claim.active_run_id}")
    raw["terminal_outcome"] = {"S": outcome}
    merge.store.client.put_item(TableName=merge.store.table, Item=raw)
    await tick(merge)
    result = await review_tick(merge)
    after, claim, node, actions = await state(merge)
    assert (claim.id, claim.generation, node.attempts) == (old_claim.id, old_claim.generation, old_node.attempts)
    assert merge.mutations == []
    assert actions[0].operation_key == old_actions[0].operation_key
    if merge.policy.limits.max_attempts_per_node == 1:
        assert after.block_code == "attempts_exhausted"
        assert len(merge.calls) == 1 and len(actions) == 1
    else:
        assert result.effects_succeeded == 1, (result, after.block_detail)
        assert after.attempts == before.attempts + 1
        assert len(merge.calls) == 2 and len(actions) == 2
        assert merge.calls[-1]["review_cycle_input"]["head_sha"] == merge.head
        assert merge.calls[-1]["review_expect"]["author_run_id"] == merge.root


@pytest.mark.parametrize("cycle", [{"max_attempts": 1}], indirect=True)
async def test_replacement_cannot_reset_exhausted_review_allowance(merge, monkeypatch):
    await replace_implementation(merge, monkeypatch, same_head=True)
    calls_before = len(merge.calls)
    await tick(merge)
    await review_tick(merge)
    execution, _, node, _ = await state(merge)
    assert execution.phase == "awaiting_review"
    assert execution.block_code == "attempts_exhausted"
    assert node.attempts == 1 and len(merge.calls) == calls_before
    assert merge.mutations == []


async def test_conflict_hands_off_to_real_repair_without_resetting_allowance(merge):
    merge.conflict = True
    await tick(merge)
    await tick(merge)
    before = (await state(merge))[0].attempts
    result = await review_tick(merge)
    assert result.effects_succeeded == 1, result
    assert merge.calls[-1]["persona"] == "agent-codex-reviewer"
    assert "merge conflict" in merge.calls[-1]["review_cycle_input"]["findings"][0]["summary"]
    execution, claim, node, _ = await state(merge)
    assert execution.attempts == before + 1 and claim.generation == 5 and node.attempts == 1


@pytest.mark.parametrize("gate", ["failed", "halted", "rejected", "awaiting_gate"])
async def test_outer_node_gates_do_not_merge(merge, gate):
    async with merge.factory() as db:
        node = await db.get(OrchestrationNode, merge.node.id)
        node.state = gate
        await db.commit()
    result = await tick(merge)
    assert result.blocked == 1 and merge.mutations == []


async def test_revocation_after_intent_prevents_effect(merge):
    async def revoke(stage, context):
        if stage == "after_intent":
            _, claim, _, _ = await state(merge)
            raw = merge.store._read(f"TENANT#{merge.node.org_id}", f"EXEC#{claim.active_run_id}")
            raw["status"] = {"S": "revoked"}
            merge.store.client.put_item(TableName=merge.store.table, Item=raw)

    await tick(merge, revoke)
    assert merge.mutations == []
    assert (await state(merge))[2].state == "running"


async def test_artifact_integrity_failure_cannot_authorize_merge(merge):
    merge.objects[merge.artifact_key] += b" "
    result = await tick(merge)
    assert result.blocked == 1 and merge.mutations == []


async def test_merge_observer_resolves_authenticated_evidence(merge):
    from src.orchestration.execution_runner import RunnerContext

    async with merge.factory() as db:
        record = (await load_execution(db, identity=merge.identity)).record
    observed = await MergeController(merge.factory, merge.merge_services)._observe(RunnerContext(merge.identity, record, datetime.now(UTC)))
    assert observed.kind.value == "ready", observed


async def test_crash_after_intent_reuses_one_merge_identity(merge):
    async def crash(stage, context):
        if stage == "after_intent":
            raise RuntimeError("simulated controller loss")

    first = await tick(merge, crash)
    assert first.errors == 1 and merge.mutations == []
    before = (await merge_actions(merge))[0].operation_key
    await tick(merge)
    await tick(merge)
    assert (await state(merge))[2].state == "passed"
    assert [row.operation_key for row in await merge_actions(merge)] == [before]
    assert len(merge.mutations) == 1


async def test_crash_after_remote_success_adopts_only_verified_historical_evidence(merge):
    async def crash(stage, context):
        if stage == "after_effect":
            raise RuntimeError("simulated lost local receipt")

    await tick(merge, crash)
    await tick(merge)
    receipt = MergeReceipt.model_validate((await merge_actions(merge))[0].detail["merge_receipt"])
    assert receipt.adopted and (await state(merge))[2].state == "passed"
    assert len(merge.mutations) == 1


async def test_unknown_outcome_keeps_claim_and_pending_action(merge):
    async def crash(stage, context):
        if stage == "after_intent":
            raise RuntimeError("stop before provider")

    await tick(merge, crash)
    before = (await merge_actions(merge))[0].operation_key
    merge.unavailable = True
    await tick(merge)
    execution, claim, node, _ = await state(merge)
    assert execution.status == "awaiting_external" and execution.pending_action_key == before
    assert claim.state == "held" and node.state == "running"
    assert merge.mutations == []


async def test_head_change_after_intent_prevents_mutation(merge):
    async def change(stage, context):
        if stage == "after_intent":
            merge.remote["pr"]["head"]["sha"] = "d" * 40
            merge.remote["graphql"]["data"]["repository"]["pullRequest"]["headRefOid"] = "d" * 40

    await tick(merge, change)
    assert merge.mutations == []
    await tick(merge)
    assert (await state(merge))[0].phase == "awaiting_review"


async def test_concurrent_ticks_mutate_once(merge):
    import asyncio

    results = await asyncio.gather(tick(merge), tick(merge))
    assert sum(report.effects_succeeded for report in results) <= 1
    assert len(merge.mutations) == 1
    await tick(merge)
    assert (await state(merge))[2].state == "passed"


async def test_code_dependencies_release_but_human_and_deployment_gates_remain(merge):
    from src.orchestration.models import OrchestrationEdge
    from src.orchestration.tick import run_tick
    from src.shared.models.base import Base

    async with merge.factory() as db:
        conn = await db.connection()
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=[OrchestrationEdge.__table__]))
        children = {}
        for name, kind, status in (
            ("code", "story", "pending"),
            ("human", "gate", "pending"),
            ("deploy", "gate", "awaiting_gate"),
            ("after-deploy", "story", "pending"),
        ):
            child = OrchestrationNode(
                org_id=merge.node.org_id, flow_id=merge.node.flow_id, epic_ref="E1", wave_ref="W1", node_ref=name, kind=kind, state=status, title=name
            )
            db.add(child)
            children[name] = child
        await db.flush()
        for name in ("code", "human"):
            db.add(OrchestrationEdge(org_id=merge.node.org_id, flow_id=merge.node.flow_id, from_node_id=merge.node.id, to_node_id=children[name].id))
        db.add(
            OrchestrationEdge(
                org_id=merge.node.org_id, flow_id=merge.node.flow_id, from_node_id=children["deploy"].id, to_node_id=children["after-deploy"].id
            )
        )
        await db.commit()
    await tick(merge)
    await tick(merge)
    async with merge.factory() as db:
        report = await run_tick(db)
        assert report.success, report
        await db.commit()
        states = {name: (await db.get(OrchestrationNode, child.id)).state for name, child in children.items()}
    assert states == {"code": "ready", "human": "awaiting_gate", "deploy": "awaiting_gate", "after-deploy": "pending"}


async def test_expanded_scope_or_halted_flow_after_intent_cannot_merge(merge):
    from src.orchestration.models import OrchestrationFlow

    async def halt(stage, context):
        if stage == "after_intent":
            async with merge.factory() as db:
                flow = await db.get(OrchestrationFlow, merge.node.flow_id)
                flow.state = "halted"
                await db.commit()

    await tick(merge, halt)
    assert merge.mutations == []
    assert (await state(merge))[2].state == "running"


async def test_live_grant_refusal_is_preserved_as_a_block(merge):
    _, claim, _, _ = await state(merge)
    raw = merge.store._read(f"TENANT#{merge.node.org_id}", f"EXEC#{claim.active_run_id}")
    raw["status"] = {"S": "revoked"}
    merge.store.client.put_item(TableName=merge.store.table, Item=raw)
    result = await tick(merge)
    execution, _, _, _ = await state(merge)
    assert result.blocked == 1 and execution.block_code == "authority_unverifiable"
    assert merge.mutations == []


@pytest.mark.parametrize("attempts,allowed", [(7, True), (8, False)])
async def test_last_remaining_attempt_is_usable_but_never_reset(merge, attempts, allowed):
    from src.orchestration.models import OrchestrationExecution

    async with merge.factory() as db:
        execution = await db.get(OrchestrationExecution, merge.execution.id)
        execution.attempts = attempts
        from src.orchestration.models import OrchestrationAction

        for index in range(attempts):
            db.add(
                OrchestrationAction(
                    org_id=execution.org_id,
                    execution_id=execution.id,
                    operation_key=f"historical-merge:{index}",
                    kind="historical_effect",
                    status="failed",
                    attempt=index + 1,
                    detail={"attempt_stage": "merge"},
                    created_at=datetime.now(UTC),
                )
            )
        await db.commit()
    result = await tick(merge)
    assert len(merge.mutations) == int(allowed), result
    execution, claim, _, _ = await state(merge)
    if allowed:
        assert execution.attempts == 8
        await tick(merge)
        assert (await state(merge))[2].state == "passed"
    else:
        assert execution.block_code == "attempts_exhausted"
    assert claim.generation == 5


async def test_current_authorization_is_committed_and_locks_released_before_provider_write(merge):
    from src.orchestration.models import OrchestrationExecution, OrchestrationFlow, OrchestrationWorkClaim

    seen = []

    async def inspect():
        async with merge.factory() as db:
            for model, identity in (
                (OrchestrationFlow, merge.node.flow_id),
                (OrchestrationExecution, merge.execution.id),
                (OrchestrationWorkClaim, merge.identity.claim_id),
            ):
                await db.scalar(select(model).where(model.id == identity).with_for_update(nowait=True))
            actions = list((await db.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == MERGE_KIND))).all())
            assert len(actions) == 1 and actions[0].status == "prepared"
            assert actions[0].detail["eligibility"]["state"] == "eligible"
            assert actions[0].detail["eligibility"]["requirements"]["required_approvals"] == 1
            seen.append(actions[0].operation_key)

    merge.on_mutation = inspect
    result = await tick(merge)
    assert result.effects_succeeded == 1 and len(seen) == 1, result


async def test_failed_intent_cannot_justify_later_manual_merge(merge):
    merge.conflict = True
    await tick(merge)
    merge.merge_remote()
    result = await tick(merge)
    assert result.blocked == 1
    assert (await state(merge))[2].state == "running"


async def test_non_story_cannot_receive_code_acceptance(merge):
    async with merge.factory() as db:
        node = await db.get(OrchestrationNode, merge.node.id)
        node.kind = "eval"
        await db.commit()
    result = await tick(merge)
    assert result.blocked == 1 and merge.mutations == []


@pytest.mark.parametrize("failure", ["provider_identity", "write_credential", "rules_withdrawn", "base_moved", "base_deleted", "base_retargeted"])
async def test_final_provider_preconditions_refuse_mutation(merge, failure):
    original = merge.mint.return_value

    async def mint(*args, **kwargs):
        if kwargs["permissions"]["contents"] == "write":
            if failure == "write_credential":
                raise RuntimeError("scoped credential unavailable")
            if failure == "rules_withdrawn":
                merge.remote["rules"][1]["parameters"]["required_approving_review_count"] = 2
            if failure == "base_moved":
                merge.remote["branch"]["commit"]["sha"] = "d" * 40
                merge.remote["graphql"]["data"]["repository"]["pullRequest"]["baseRef"]["target"]["oid"] = "d" * 40
            if failure == "base_deleted":
                merge.remote["graphql"]["data"]["repository"]["pullRequest"]["baseRef"] = None
            if failure == "base_retargeted":
                merge.remote["graphql"]["data"]["repository"]["pullRequest"]["baseRef"]["name"] = "other"
        return original

    merge.mint.side_effect = mint

    async def change_identity(stage, context):
        if stage == "after_intent" and failure == "provider_identity":
            merge.remote["pr"]["base"]["repo"]["id"] = 999

    await tick(merge, change_identity)
    assert merge.mutations == []
    execution, claim, node, _ = await state(merge)
    assert node.state == "running" and claim.state == "held"
    assert execution.phase == "merge_ready"


async def test_artifact_from_another_run_namespace_cannot_authorize_merge(merge):
    async with merge.factory() as db:
        row = await db.scalar(select(OrchestrationAction).where(OrchestrationAction.kind == "review_evidence"))
        row.artifact_ref = row.artifact_ref.replace("/review-result/", "/another-run/review-result/")
        await db.commit()
    result = await tick(merge)
    assert result.blocked == 1 and merge.mutations == []
    assert "namespace" in (await state(merge))[0].block_detail


async def test_eligibility_conflict_dispatches_repair_without_merge(merge):
    merge.remote["pr"].update(mergeable=False, mergeable_state="dirty")
    await tick(merge)
    assert (await state(merge))[0].phase == "repairing"
    result = await review_tick(merge)
    assert result.effects_succeeded == 1 and merge.mutations == []
    assert merge.calls[-1]["persona"] == "agent-codex-reviewer"


async def test_github_second_precision_merge_timestamp_remains_verifiable(merge):
    await tick(merge)
    action = (await merge_actions(merge))[0]
    when = datetime.fromisoformat(action.detail["eligibility"]["observed_at"]).replace(microsecond=0)
    merge.remote["pr"]["merged_at"] = when.isoformat()
    result = await tick(merge)
    assert (await state(merge))[2].state == "passed", result
    receipt = MergeReceipt.model_validate((await merge_actions(merge))[0].detail["merge_receipt"])
    assert receipt.merged_at == when
    with pytest.raises(ValueError, match="chronological"):
        MergeReceipt.model_validate({**receipt.model_dump(), "eligibility_observed_at": when + timedelta(seconds=1)})


async def test_protected_merge_with_default_pending_container_settles(merge):
    """Real flows retain the default container state while their nodes run."""
    from src.orchestration.models import OrchestrationFlow

    async with merge.factory() as db:
        flow = await db.get(OrchestrationFlow, merge.node.flow_id)
        flow.state = "pending"
        await db.commit()
    first = await tick(merge)
    assert first.effects_succeeded == 1, (await state(merge))[0].block_detail
    await tick(merge)
    execution, claim, node, _ = await state(merge)
    assert node.state == "passed"
    assert execution.phase == "concluded"
    assert claim.generation == merge.identity.claim_generation
    assert len(merge.mutations) == 1
    async with merge.factory() as db:
        assert (await db.get(OrchestrationFlow, merge.node.flow_id)).state == "pending"


@pytest.mark.parametrize("gate", ["halted", "failed", "completed", "rejected_at_gate"])
async def test_inactive_container_still_prevents_protected_merge(merge, gate):
    from src.orchestration.models import OrchestrationFlow

    async with merge.factory() as db:
        flow = await db.get(OrchestrationFlow, merge.node.flow_id)
        flow.state = gate
        await db.commit()
    result = await tick(merge)
    assert result.blocked == 1
    assert merge.mutations == []
    assert (await state(merge))[2].state == "running"


async def save_reviewer_ci(ctx):
    from src.orchestration.merge_evidence import GitHubMergeObserver, evaluate_observation, evaluate_required_checks
    from src.orchestration.reviewer_ci_receipt import record

    execution, claim, node, _ = await state(ctx)
    context = SimpleNamespace(execution=execution, identity=ctx.identity)
    async with ctx.factory() as db:
        binding = await db.get(OrchestrationPullRequestBinding, ctx.binding.id)
        provider_state = await ctx.merge_services.provider.read(binding)
        review = await ctx.merge_services.review(db, context, node, binding, claim.active_run_id, provider_state)
        observation = await GitHubMergeObserver(ctx.merge_services.provider.client, "scoped-test-token", lambda: datetime.now(UTC)).observe(binding)
        _, checks = evaluate_required_checks(observation)
        await record(
            db,
            execution=execution,
            identity=ctx.identity,
            binding=binding,
            run_id=claim.active_run_id,
            review=review,
            observation=observation,
            eligibility=evaluate_observation(observation),
            checks=checks,
        )
        await db.commit()
    return context, review, claim.active_run_id


async def test_reviewer_merge_consumes_pre_merge_ci_without_rediscovery(merge, monkeypatch):
    await save_reviewer_ci(merge)
    merge.merge_remote()
    merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
    observer = AsyncMock(side_effect=AssertionError("must consume recorded CI"))
    monkeypatch.setattr("src.orchestration.merge_controller.GitHubMergeObserver.observe", observer)
    await tick(merge)
    assert (await state(merge))[2].state == "passed"
    observer.assert_not_awaited()
    verification = (await merge_actions(merge))[0].detail["post_merge_verification"]
    assert verification["pre_merge_ci"]["head_sha"] == merge.head
    assert verification["pre_merge_ci"]["eligible"] is True


@pytest.mark.parametrize("change", ["head", "run", "target", "review", "provider", "after_merge", "tamper", "new_failure"])
async def test_ci_receipt_cannot_cover_another_delivery_or_override_later_failure(merge, change):
    from src.orchestration.reviewer_ci_receipt import KIND, accepted

    context, review, run_id = await save_reviewer_ci(merge)
    merge.merge_remote()
    async with merge.factory() as db:
        binding = await db.get(OrchestrationPullRequestBinding, merge.binding.id)
        provider_state = await merge.merge_services.provider.read(binding)
        if change == "head":
            provider_state = replace(provider_state, head_sha="e" * 40)
        elif change == "target":
            provider_state = replace(provider_state, base_ref="release")
        elif change == "run":
            run_id = "another-reviewer"
        elif change == "review":
            review = replace(review, artifact_ref="s3://different/review")
        elif change == "provider":
            binding.provider = "gitlab"
            binding.provider_instance = "https://gitlab.example.test"
        elif change == "after_merge":
            provider_state = replace(provider_state, merged_at="2000-01-01T00:00:00+00:00")
        elif change == "tamper":
            action = await db.scalar(select(OrchestrationAction).where(OrchestrationAction.kind == KIND))
            action.detail = {**action.detail, "base_sha": "e" * 40}
            await db.flush()
        elif change == "new_failure":
            merge.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
            await save_reviewer_ci(merge)
        assert await accepted(db, context=context, binding=binding, run_id=run_id, review=review, state=provider_state) is None
