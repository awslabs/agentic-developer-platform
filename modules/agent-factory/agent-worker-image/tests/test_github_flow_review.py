"""The actual self-review response, native publisher and durable producer together."""

# ruff: noqa: F811 -- reuse the protected delivery fixture

import json
from copy import deepcopy

import pytest
from adp_review import client
from lib import codex_review_delivery as finalizer
from lib import github_flow_review, review_result

from tests.test_codex_review_delivery import finish, setup  # noqa: F401
from tests.test_review_delivery import EXPECT, HEAD


@pytest.fixture
def remote(monkeypatch):
    comments, writes = [], []
    pr = {"number": 77, "node_id": "PR_bound", "head": {"sha": HEAD},
          "base": {"repo": {"id": 1234, "full_name": "org/repo"}}, "user": {"id": 8, "type": "Bot"}}
    state = {"formal_status": 422, "formal_body": {"errors": ["Can not approve your own pull request"]},
             "pr": pr, "comments": comments, "writes": writes, "after": None, "comment_change": {}}
    root = "/repos/org/repo"

    def api(method, path, payload, token):
        assert token == "token"
        if method == "POST":
            writes.append((path, deepcopy(payload)))
        if path == root + "/pulls/77/reviews":
            return state["formal_status"], json.dumps(state["formal_body"])
        if path == root + "/pulls/77":
            return 200, json.dumps(state["after"] if comments and state["after"] is not None else state["pr"])
        if path.startswith(root + "/issues/77/comments?"):
            return 200, json.dumps(comments)
        assert path == root + "/issues/77/comments" and method == "POST"
        value = {"id": 19, "body": payload["body"], "user": {"id": 8, "type": "Bot"},
                 "performed_via_github_app": {"id": 12}, **state["comment_change"]}
        comments.append(value)
        return 201, json.dumps(value)

    monkeypatch.setattr(client, "_api", api)
    monkeypatch.setattr(finalizer, "mint_review_token", lambda **kw: ("token", "default"))
    monkeypatch.setattr(finalizer, "submit_review", client.submit_review)
    return state


def test_real_self_review_becomes_verified_engine_candidate_not_formal_approval(setup, remote):
    finish(setup)
    doc = setup.uploaded[0]
    parsed = review_result.contract_models().ReviewResult.model_validate(doc)
    assert parsed.publication.outcome.value == "engine-recorded"
    assert not parsed.publication_blockers()
    assert doc["lineage"]["author_run_id"] != doc["lineage"]["reviewer_run_id"]
    assert doc["publication"]["reference"] == "github-comment:77:19"
    submission = json.loads(setup.delivery.report_path.read_text())["submission"]
    assert submission["verdict_recorded"] is False
    assert submission["refusal_reason"] == "self_review"
    assert "state" not in submission  # no invented APPROVED/COMMENTED state
    assert len(remote["writes"]) == 2
    assert remote["comments"][0]["body"].startswith("## agent-codex-reviewer — APPROVE\n")
    original = setup.delivery.result_path.read_bytes()
    finish(setup)
    assert len(remote["writes"]) == 2
    assert setup.delivery.result_path.read_bytes() == original


def test_provider_replay_reuses_same_comment_after_worker_receipt_loss(setup, remote):
    first = github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Reviewed", token="token")
    second = github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Reviewed", token="token")
    assert first == second
    assert len(remote["comments"]) == len(remote["writes"]) == 1
    with pytest.raises(client.ReviewError, match="conflict"):
        github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Different analysis", token="token")
    assert len(remote["writes"]) == 1


def test_duplicate_publication_marker_is_not_silently_selected(setup, remote):
    github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Reviewed", token="token")
    remote["comments"].append({**remote["comments"][0], "id": 20})
    with pytest.raises(client.ReviewError, match="conflict"):
        github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Reviewed", token="token")
    assert len(remote["writes"]) == 1


@pytest.mark.parametrize("change", ["head", "repo", "node", "author", "after", "comment", "attribution"])
def test_native_binding_mismatch_never_produces_completed_review(setup, remote, change):
    if change == "head":
        remote["pr"]["head"]["sha"] = "b" * 40
    elif change == "repo":
        remote["pr"]["base"]["repo"]["id"] = 999
    elif change == "node":
        remote["pr"]["node_id"] = "PR_other"
    elif change == "author":
        remote["pr"]["user"]["type"] = "User"
    elif change == "after":
        remote["after"] = deepcopy(remote["pr"])
        remote["after"]["head"]["sha"] = "b" * 40
    elif change == "comment":
        remote["comment_change"]["body"] = "altered"
    else:
        remote["comment_change"]["performed_via_github_app"] = None
    finish(setup)
    result = review_result.contract_models().ReviewResult.model_validate(setup.uploaded[0])
    assert result.publication.outcome.value == "failed"
    assert result.publication_blockers()


@pytest.mark.parametrize("status,payload", [(422, {"errors": ["Invalid commit"]}), (403, {}), (500, {})])
def test_other_errors_do_not_use_engine_fallback(setup, remote, status, payload):
    remote.update(formal_status=status, formal_body=payload)
    finish(setup)
    assert setup.uploaded[0]["publication"]["outcome"] == "failed"
    assert remote["comments"] == []


def test_downgraded_formal_review_is_not_reinterpreted_as_self_review(setup, remote):
    remote.update(formal_status=200, formal_body={"state": "COMMENTED", "id": 8, "commit_id": HEAD})
    finish(setup)
    assert setup.uploaded[0]["publication"]["outcome"] == "refused"
    assert not any("adp-flow-review:" in comment["body"] for comment in remote["comments"])


@pytest.mark.parametrize("defect", ["disabled", "same_run"])
def test_engine_publisher_requires_protected_distinct_reviewer(setup, remote, monkeypatch, defect):
    if defect == "disabled":
        monkeypatch.setenv("ADP_AGENT_AUTHORITY_ENABLED", "false")
    else:
        monkeypatch.setenv("ADP_MESSAGE_ID", EXPECT["author_run_id"])
    with pytest.raises(client.ReviewError, match="assignment mismatch"):
        github_flow_review.submit(EXPECT, head=HEAD, verdict="approve", body="Reviewed", token="token")
    assert remote["writes"] == []


def test_historical_refusal_is_replayed_immutably_without_new_publication(setup, remote, monkeypatch):
    monkeypatch.setattr(finalizer, "submit_review", lambda **kw: {
        "outcome": "pending_approval", "verdict_recorded": False, "refusal_reason": "self_review",
    })
    finish(setup)
    refused = setup.delivery.result_path.read_bytes()
    monkeypatch.setattr(finalizer, "submit_review", client.submit_review)
    finish(setup)
    assert setup.delivery.result_path.read_bytes() == refused
    assert setup.uploaded[-1]["publication"]["outcome"] == "refused"
    assert remote["writes"] == []


def test_retryable_gateway_read_replays_same_result_without_review_or_publication_rerun(setup, remote, monkeypatch):
    upload = finalizer.status_gateway_client.upload_review_result
    attempts = []

    def temporary_outage(data):
        attempts.append(data)
        if len(attempts) == 1:
            raise finalizer.status_gateway_client.StatusGatewayError("unavailable", retryable=True)
        return upload(data)

    monkeypatch.setattr(finalizer.status_gateway_client, "upload_review_result", temporary_outage)
    with pytest.raises(finalizer.status_gateway_client.StatusGatewayError) as caught:
        finish(setup)
    assert caught.value.retryable
    finish(setup)
    assert attempts[0] == attempts[1]
    assert len(remote["writes"]) == 2  # original refused formal submission and one native comment
    assert setup.uploaded[0]["publication"]["outcome"] == "engine-recorded"
