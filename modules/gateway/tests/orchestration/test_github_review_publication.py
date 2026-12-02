"""Authenticated native publication and the real protected PostgreSQL ingestion seam."""

# ruff: noqa: F401, F811 -- imported PostgreSQL fixtures are dependencies of the local tests

import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from src.orchestration.github_review_publication import ReviewPublicationUnavailable, verify_review_publication
from src.orchestration.models import OrchestrationAction
from src.orchestration.review_evidence import ReviewEvidenceError, _contract_models, parse_review_result
from tests.orchestration.test_review_ingest_postgres import (
    APPROVE,
    HEAD,
    INSTALLATION,
    ORG,
    PR_NODE,
    PR_NUMBER,
    REPO,
    REPO_ID,
    REVIEWER_RUN,
    document,
    head_bound_check_refs,
    ingest,
    pg_engine,  # noqa: F401
    pg_server,
    pg_url,
    provider,
    sessions,
    story,
)


def engine_document(body):
    body = deepcopy(body)
    body["publication"] = {
        "outcome": "engine-recorded",
        "published_head_sha": HEAD,
        "reference": f"github-comment:{PR_NUMBER}:19",
        "detail": "Native rules remain authoritative.",
    }
    body["publication"]["content_sha256"] = hashlib.sha256(comment_for(body)["body"].encode()).hexdigest()
    return body


def comment_for(body):
    return {
        "id": 19,
        "updated_at": "2026-10-01T00:00:00Z",
        "user": {"id": 8, "type": "Bot", "login": "shared-app[bot]"},
        "performed_via_github_app": {"id": 12},
        "body": _contract_models().github_engine_review_body(
            repository_id=body["repository"]["provider_repository_id"],
            pr_node_id=body["subject"]["provider_pr_node_id"],
            pr_number=body["subject"]["pr_number"],
            reviewer_run_id=body["lineage"]["reviewer_run_id"],
            head_sha=body["subject"]["reviewed_head_sha"],
            verdict=body["verdict"],
            body="Inspected functional and security behavior.",
        ),
    }


@pytest.fixture
def remote(monkeypatch):
    client_type = httpx.AsyncClient
    state = {"comments": [], "calls": [], "status": 200, "pagination": False, "after": None}
    state["pr"] = {
        "number": PR_NUMBER,
        "node_id": PR_NODE,
        "head": {"sha": HEAD},
        "base": {"repo": {"id": REPO_ID, "full_name": REPO}},
        "user": {"id": 8, "type": "Bot"},
    }

    def respond(request):
        state["calls"].append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.url.path == f"/repos/{REPO}/pulls/{PR_NUMBER}":
            if state["after"] and len(state["calls"]) > 2:
                return httpx.Response(200, json=state["after"])
            return httpx.Response(200, json=state["pr"])
        assert request.url.path == f"/repos/{REPO}/issues/{PR_NUMBER}/comments"
        headers = {"Link": '<https://api.github.com/next>; rel="next"'} if state["pagination"] else {}
        return httpx.Response(state["status"], json=state["comments"], headers=headers)

    credentials = AsyncMock(return_value=(12, "test-key"))
    mint = AsyncMock(return_value=("test-token", "2099-01-01T00:00:00Z"))
    monkeypatch.setattr("src.knowledge.github_app_service.resolve_tenant_app_credentials", credentials)
    monkeypatch.setattr("src.knowledge.github_app_service.mint_installation_token_with_expiry", mint)
    monkeypatch.setattr(
        "src.orchestration.github_review_publication.httpx.AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)
    )
    state["mint"] = mint
    return state


def bound():
    return SimpleNamespace(
        org_id=ORG, repo=REPO, pr_number=PR_NUMBER, provider_repository_id=REPO_ID, provider_pr_node_id=PR_NODE, installation_id=INSTALLATION
    )


async def test_native_publication_requires_app_and_assignment_not_a_formal_approval(remote):
    body = engine_document(APPROVE)
    remote["comments"] = [comment_for(body)]
    await verify_review_publication(bound(), parse_review_result(body))
    assert len(remote["calls"]) == 3
    assert remote["mint"].call_args.args[2] == INSTALLATION
    assert remote["mint"].call_args.kwargs == {
        "repositories": [REPO.split("/")[1]],
        "permissions": {"metadata": "read", "pull_requests": "read"},
    }


@pytest.mark.parametrize(
    "defect",
    [
        "app",
        "human",
        "author",
        "reference",
        "head",
        "moved",
        "repo",
        "pr",
        "node",
        "run",
        "marker",
        "content",
        "missing",
        "withdrawn",
        "stale",
        "undated",
        "pagination",
        "unavailable",
        "rewritten",
    ],
)
async def test_unverifiable_native_evidence_refuses(remote, defect):
    body = engine_document(APPROVE)
    comment = comment_for(body)
    remote["comments"] = [comment]
    if defect == "app":
        comment["performed_via_github_app"]["id"] = 99
    elif defect == "human":
        comment["user"]["type"] = "User"
    elif defect == "author":
        comment["user"]["id"] = 99
    elif defect == "reference":
        comment["id"] = 20
    elif defect == "head":
        remote["pr"]["head"]["sha"] = "b" * 40
    elif defect == "moved":
        remote["after"] = deepcopy(remote["pr"])
        remote["after"]["head"]["sha"] = "b" * 40
    elif defect == "repo":
        remote["pr"]["base"]["repo"]["id"] += 1
    elif defect == "pr":
        remote["pr"]["number"] += 1
    elif defect == "node":
        remote["pr"]["node_id"] = "PR_other"
    elif defect == "run":
        other = deepcopy(body)
        other["lineage"]["reviewer_run_id"] = "different-reviewer"
        comment["body"] = comment_for(other)["body"]
    elif defect == "marker":
        comment["body"] = comment["body"].replace("adp-flow-review:", "untrusted:")
    elif defect == "content":
        comment["body"] = comment["body"].replace("Inspected", "Fabricated")
    elif defect == "rewritten":
        comment["body"] = _contract_models().github_engine_review_body(
            repository_id=REPO_ID,
            pr_node_id=PR_NODE,
            pr_number=PR_NUMBER,
            reviewer_run_id=body["lineage"]["reviewer_run_id"],
            head_sha=HEAD,
            verdict="approve",
            body="Edited analysis and a new hash.",
        )
    elif defect == "missing":
        remote["comments"] = []
    elif defect == "withdrawn":
        remote["comments"].append(
            {**deepcopy(comment), "id": 20, "updated_at": "2026-10-02T00:00:00Z", "body": "## agent-codex-reviewer — REQUEST CHANGES\nWithdrawn."}
        )
    elif defect == "stale":
        comment["body"] = comment["body"].replace(HEAD, "b" * 40)
    elif defect == "undated":
        del comment["updated_at"]
    elif defect == "pagination":
        remote["pagination"] = True
    else:
        remote["status"] = 403
    with pytest.raises(ReviewEvidenceError, match="could not be verified"):
        await verify_review_publication(bound(), parse_review_result(body))


@pytest.mark.parametrize("status", [408, 429, 500, 503])
async def test_transient_read_failure_remains_retryable_without_replacing_evidence(remote, status):
    body = engine_document(APPROVE)
    before = deepcopy(body)
    remote["comments"] = [comment_for(body)]
    remote["status"] = status
    with pytest.raises(ReviewPublicationUnavailable):
        await verify_review_publication(bound(), parse_review_result(body))
    assert body == before
    remote["status"] = 200
    await verify_review_publication(bound(), parse_review_result(body))
    assert all(call.method == "GET" for call in remote["calls"])


async def test_real_ingestion_records_shared_app_review_with_protected_distinct_run(story, sessions, remote):
    body = engine_document(document(story))
    remote["comments"] = [comment_for(body)]
    with provider(checks=head_bound_check_refs(body)):
        result = await ingest(story, sessions, body)
    assert result.recorded and result.evidence.is_complete_review
    async with sessions() as db:
        row = (await db.scalars(select(OrchestrationAction))).one()
        assert row.detail["complete_review"] == "true"
        assert row.detail["publication_outstanding"] == "false"
        assert row.detail["publication"] == "engine-recorded"
    assert result.evidence.result.lineage.reviewer_run_id == REVIEWER_RUN


@pytest.mark.parametrize("defect", ["run", "author", "claim", "head", "publication"])
async def test_forged_or_stale_engine_result_cannot_enter_ledger(story, sessions, remote, defect):
    body = engine_document(document(story))
    remote["comments"] = [comment_for(body)]
    if defect == "run":
        body["lineage"]["reviewer_run_id"] = "not-authenticated"
    elif defect == "author":
        body["lineage"]["author_run_id"] = REVIEWER_RUN
    elif defect == "claim":
        body["authority"]["claim_generation"] += 1
    elif defect == "head":
        body["subject"]["reviewed_head_sha"] = body["publication"]["published_head_sha"] = "b" * 40
    else:
        remote["comments"][0]["performed_via_github_app"]["id"] = 99
    with provider(checks=head_bound_check_refs(body)):
        result = await ingest(story, sessions, body)
    assert not result.recorded
    async with sessions() as db:
        assert (await db.scalars(select(OrchestrationAction))).all() == []
