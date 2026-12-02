# ruff: noqa: F811
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agentauth import task_tool_routes as routes
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_release_repair_review import observe_repair_review
from src.agentauth.task_repository_publication import publication_url, task_publication_branch
from tests.agentauth.test_task_release_routes import release_authority
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT
from tests.agentauth.test_task_tool_authorization import authority  # noqa: F401


@pytest.fixture
def review(authority, monkeypatch):
    release, repository = release_authority(authority)
    task_id = authority.identity.task_id
    binding = repository["binding"]
    source = release["configuration"]["sources"][0]["record_revision"]
    head = "b" * 40
    number = 21
    publication = {
        "operation_status": "confirmed",
        "binding": {"identity": {"task_id": task_id}, "repository_binding": repository},
        "result": {
            "task_id": task_id,
            "provider": "github",
            "repository_id": binding["repository_id"],
            "source_revision": source,
            "provider_head": head,
            "branch": task_publication_branch(task_id),
            "number": number,
            "url": publication_url(binding, number),
            "state": "open",
            "draft": False,
        },
    }
    pull = {
        "number": number,
        "html_url": publication["result"]["url"],
        "head": {"sha": head, "ref": publication["result"]["branch"], "repo": {"id": int(binding["repository_id"])}},
        "base": {"ref": binding["base_branch"], "repo": {"id": int(binding["repository_id"])}},
        "state": "open",
        "merged": False,
        "draft": False,
        "user": {"id": 18},
    }
    monkeypatch.setattr("src.agentauth.task_release_repair_review.authorize_source_connection", AsyncMock(return_value=42))

    async def scoped_token(**kwargs):
        assert kwargs["permissions"] == {"pull_requests": "read", "checks": "read", "metadata": "read", "contents": "read", "administration": "read"}
        return "test-token"

    monkeypatch.setattr("src.agentauth.task_release_repair_review.installation_token", scoped_token)
    return authority, release, repository, publication, pull, [], []


async def inspect(review, policy=None):
    authority, release, repository, publication, pull, reviews, checks = review
    authorized = AsyncMock()

    def respond(request):
        assert request.method == "GET"
        if request.url.path in {
            "/repos/example/release/branches/main",
            "/repos/example/release/rules/branches/main",
            "/repos/example/release/branches/main/protection",
        }:
            if policy is None:
                return httpx.Response(403)
            if request.url.path.endswith("/protection"):
                return httpx.Response(200, json=policy.get("protection"))
            if request.url.path.endswith("/rules/branches/main"):
                return httpx.Response(200, json=policy.get("rules", []))
            return httpx.Response(200, json={"protected": bool(policy.get("protection"))})
        if request.url.path == "/repos/example/release/pulls/21":
            return httpx.Response(200, json=pull)
        if request.url.path == "/repos/example/release/commits/" + "c" * 40 + "/check-runs":
            return httpx.Response(200, json={"total_count": len(checks), "check_runs": checks})
        assert request.url.path == "/repos/example/release/pulls/21/reviews"
        return httpx.Response(200, json=reviews)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await observe_repair_review(
            db=None,
            tenant=authority.identity.tenant,
            task_id=authority.identity.task_id,
            release=release,
            repository=repository,
            publication=publication,
            reauthorize=authorized,
            provider_client=client,
        )
    assert authorized.await_count >= 2
    return result


@pytest.mark.asyncio
async def test_published_repair_is_read_only_and_does_not_claim_approval(review):
    result = await inspect(review)
    assert result == {
        "status": "awaiting_review",
        "pr_number": 21,
        "pr_url": review[3]["result"]["url"],
        "head_revision": "b" * 40,
        "merge_revision": None,
        "approval": "unverified",
        "approval_gate": "unverified",
        "critical_suites": "unverified",
        "merged_revision_checks": None,
    }


@pytest.mark.asyncio
async def test_merged_repair_is_not_an_approved_or_retested_release(review):
    review[4].update(state="closed", merged=True, merge_commit_sha="c" * 40)
    review[1]["pipeline"]["release_contract"] = RELEASE_CONTRACT
    result = await inspect(review)
    assert result["status"] == "merged_unverified"
    assert result["merge_revision"] == "c" * 40
    assert result["approval"] == result["critical_suites"] == "unverified"
    assert result["merged_revision_checks"]["status"] == "missing_report"


@pytest.mark.parametrize("outcome", ["passed", "failed_or_pending", "missing_report", "ambiguous", "wrong_revision"])
@pytest.mark.asyncio
async def test_merged_revision_checks_are_bound_to_exact_commit_and_complete_suites(review, outcome):
    review[4].update(state="closed", merged=True, merge_commit_sha="c" * 40)
    review[1]["pipeline"]["release_contract"] = RELEASE_CONTRACT
    check = {"id": 10, "name": "integration", "head_sha": "c" * 40, "status": "completed", "conclusion": "success"}
    review[6].append(check)
    if outcome == "failed_or_pending":
        check["conclusion"] = "failure"
    elif outcome == "missing_report":
        check["name"] = "unselected"
    elif outcome == "ambiguous":
        review[6].append({**check, "id": 11})
    elif outcome == "wrong_revision":
        check["head_sha"] = "d" * 40
    if outcome in {"ambiguous", "wrong_revision"}:
        with pytest.raises(OperationRefusedError, match="ambiguous|identity"):
            await inspect(review)
    else:
        observed = await inspect(review)
        assert observed["merged_revision_checks"]["status"] == outcome
        assert observed["approval_gate"] == "unverified"


@pytest.mark.asyncio
async def test_only_fresh_independent_review_on_published_head_is_observed(review):
    review[5].extend(
        [
            {"id": 1, "user": {"id": 18}, "state": "APPROVED", "commit_id": "b" * 40},
            {"id": 2, "user": {"id": 19}, "state": "APPROVED", "commit_id": "c" * 40},
        ]
    )
    assert (await inspect(review))["approval"] == "unverified"


@pytest.mark.asyncio
async def test_merged_review_with_outstanding_change_request_cannot_reuse_premerge_approval(review):
    review[4].update(state="closed", merged=True, merge_commit_sha="c" * 40)
    review[1]["pipeline"]["release_contract"] = RELEASE_CONTRACT
    review[5].extend(
        [
            {"id": 1, "user": {"id": 19}, "state": "APPROVED", "commit_id": "b" * 40},
            {"id": 2, "user": {"id": 20}, "state": "CHANGES_REQUESTED", "commit_id": "b" * 40},
        ]
    )
    result = await inspect(review)
    assert result["approval"] == "unverified"
    assert "approved_review_ids" not in result


@pytest.mark.parametrize(
    ("required", "opinions", "mergeable", "expected"),
    [
        (1, [(19, "APPROVED", "b")], "clean", True),
        (2, [(19, "APPROVED", "b")], "clean", False),
        (1, [(19, "APPROVED", "b"), (20, "CHANGES_REQUESTED", "b")], "clean", False),
        (1, [(19, "APPROVED", "b")], "blocked", False),
        (1, [(19, "APPROVED", "c")], "clean", False),
    ],
)
@pytest.mark.asyncio
async def test_unmerged_review_observes_effective_approval_policy_without_granting_dispatch(review, required, opinions, mergeable, expected):
    review[4].update(mergeable=True, mergeable_state=mergeable)
    review[5].extend(
        {"id": index, "user": {"id": reviewer}, "state": state, "commit_id": revision * 40}
        for index, (reviewer, state, revision) in enumerate(opinions, 1)
    )
    policy = {
        "rules": [
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": required,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "dismiss_stale_reviews_on_push": False,
                    "required_review_thread_resolution": False,
                },
            }
        ]
    }
    result = await inspect(review, policy)
    assert (result["approval_gate"] == "policy_observed") is expected
    if expected:
        assert result["approval_policy"] == {"head_revision": "b" * 40, "review_ids": [1], "required_approvals": required}
    else:
        assert "approval_policy" not in result


@pytest.mark.parametrize("extra", [{"type": "merge_queue", "parameters": {}}, {"type": "unsupported", "parameters": {}}])
@pytest.mark.asyncio
async def test_unhandled_repository_policy_does_not_become_approval(review, extra):
    review[4].update(mergeable=True, mergeable_state="clean")
    review[5].append({"id": 1, "user": {"id": 19}, "state": "APPROVED", "commit_id": "b" * 40})
    result = await inspect(review, {"rules": [extra]})
    assert result["approval_gate"] == "unverified"


@pytest.mark.parametrize(
    ("protection", "expected"),
    [
        (
            {
                "required_pull_request_reviews": {
                    "required_approving_review_count": 1,
                    "require_code_owner_reviews": False,
                    "require_last_push_approval": False,
                }
            },
            True,
        ),
        (
            {
                "required_pull_request_reviews": {
                    "required_approving_review_count": 2,
                    "require_code_owner_reviews": False,
                    "require_last_push_approval": False,
                }
            },
            False,
        ),
        (
            {
                "required_pull_request_reviews": {
                    "required_approving_review_count": 1,
                    "require_code_owner_reviews": True,
                    "require_last_push_approval": False,
                }
            },
            False,
        ),
        (
            {
                "required_pull_request_reviews": {
                    "required_approving_review_count": 1,
                    "require_code_owner_reviews": False,
                    "require_last_push_approval": True,
                }
            },
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_protected_branch_requirements_are_not_inferred_from_one_review(review, protection, expected):
    review[4].update(mergeable=True, mergeable_state="clean")
    review[5].append({"id": 1, "user": {"id": 19}, "state": "APPROVED", "commit_id": "b" * 40})
    protection["required_pull_request_reviews"]["dismiss_stale_reviews"] = False
    result = await inspect(review, {"protection": protection})
    assert (result["approval_gate"] == "policy_observed") is expected


@pytest.mark.asyncio
async def test_unreadable_policy_retains_unverified_gate(review):
    review[4].update(mergeable=True, mergeable_state="clean")
    review[5].append({"id": 1, "user": {"id": 19}, "state": "APPROVED", "commit_id": "b" * 40})
    assert (await inspect(review))["approval_gate"] == "unverified"
    review[5].append({"id": 3, "user": {"id": 19}, "state": "APPROVED", "commit_id": "b" * 40})
    result = await inspect(review)
    assert result["approval"] == "review_observed_on_head"
    assert result["approval_gate"] == "unverified"
    assert result["status"] == "awaiting_review"
    assert result["critical_suites"] == "unverified"
    review[5].append({"id": 4, "user": {"id": 19}, "state": "DISMISSED", "commit_id": "b" * 40})
    assert (await inspect(review))["approval"] == "unverified"


@pytest.mark.asyncio
async def test_malformed_review_cannot_produce_approval(review):
    review[5].append({"id": 3, "user": None, "state": "APPROVED", "commit_id": "b" * 40})
    with pytest.raises(OperationRefusedError, match="review response"):
        await inspect(review)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head", {"sha": "c" * 40, "ref": "changed", "repo": {"id": 123}}),
        ("base", {"ref": "other", "repo": {"id": 123}}),
        ("state", "closed"),
        ("draft", True),
        ("merged", True),
        ("merge_commit_sha", "not-a-revision"),
        ("html_url", "https://github.com/example/release/pull/22"),
        ("number", 22),
        ("head", {"sha": "b" * 40, "ref": "changed", "repo": None}),
        ("base", {"ref": "main", "repo": []}),
    ],
)
@pytest.mark.asyncio
async def test_changed_or_malformed_provider_identity_is_refused(review, field, value):
    review[4][field] = value
    if field == "merge_commit_sha":
        review[4].update(state="closed", merged=True)
    with pytest.raises(OperationRefusedError):
        await inspect(review)


@pytest.mark.parametrize("change", ["identity", "binding", "receipt", "uncertain", "target"])
@pytest.mark.asyncio
async def test_unbound_or_uncertain_publication_is_refused(review, change):
    publication = review[3]
    if change == "identity":
        publication["binding"]["identity"] = None
    elif change == "binding":
        publication["binding"] = []
    elif change == "receipt":
        publication["result"]["provider_head"] = "c" * 40
    elif change == "uncertain":
        publication["operation_status"] = "pending"
    else:
        publication["binding"]["publication_target"] = {"id": "different"}
    with pytest.raises(OperationRefusedError):
        await inspect(review)


@pytest.mark.asyncio
async def test_connection_change_during_provider_read_is_refused(review, monkeypatch):
    connection = AsyncMock(side_effect=[42, 43])
    monkeypatch.setattr("src.agentauth.task_release_repair_review.authorize_source_connection", connection)
    with pytest.raises(OperationRefusedError, match="connection changed"):
        await inspect(review)


@pytest.mark.parametrize("status", ["confirmed", "pending"])
def test_release_inspect_routes_bound_review_without_granting_approval(review, monkeypatch, status):
    authority, release, _, publication, _, _, _ = review
    publication["operation_status"] = status
    db = SimpleNamespace(expire_all=lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", AsyncMock(return_value={"source_revision": "a" * 40}))
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_failure_evidence", lambda *args: None)
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", lambda *args: None)
    observed = AsyncMock(return_value={"status": "merged_unverified", "approval": "unverified"})
    monkeypatch.setattr("src.agentauth.task_release_repair_review.observe_repair_review", observed)
    authority.repo._get.side_effect = lambda partition, key: {"RELEASE#FAILURE#" + "a" * 40: {"diagnostics": {}}, "PUBLICATION#v1": publication}.get(
        key
    )
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "review", "operation": "inspect", "payload": {}},
        )
    assert response.status_code == 200, response.text
    if status == "confirmed":
        observed.assert_awaited_once()
        assert response.json()["result"]["repair_review"] == {"status": "merged_unverified", "approval": "unverified"}
    else:
        observed.assert_not_awaited()
        assert response.json()["result"]["repair_review"] == {"status": "publication_unconfirmed"}
