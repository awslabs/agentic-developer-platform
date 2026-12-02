"""Publication replay and interrupted merge verification use native MR identity."""
import io
import json
from types import SimpleNamespace

import pytest

from lib import gitlab_flow_review as review
from lib import status_gateway_client

HEAD = "a" * 40
INSTANCE = "https://gitlab.example.test"
REPO = "tenant/product/service"


@pytest.fixture
def remote(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("fixture-token")
    for key, value in {"ADP_GITLAB_INSTANCE": INSTANCE, "ADP_GITLAB_PROJECT_ID": "5", "ADP_MESSAGE_ID": "run-a",
                       "TARGET_REPO": REPO, "ADP_GITLAB_TOKEN_FILE": str(token)}.items():
        monkeypatch.setenv(key, value)
    state = SimpleNamespace(notes=[], writes=0, head=HEAD)
    state.mr = dict(id=32, iid=9, sha=HEAD, project_id=5, source_project_id=5, target_project_id=5,
                    state="merged", merge_commit_sha="b" * 40)
    def request(req, **kwargs):
        assert req.get_header("Private-token") == "fixture-token"
        assert req.full_url.startswith(INSTANCE + "/api/v4/projects/5/merge_requests/9")
        if req.get_method() == "POST":
            state.writes += 1
            note = dict(id=77, **json.loads(req.data))
            state.notes.append(note)
            value = note
        elif "/notes?" in req.full_url:
            value = state.notes
        else:
            value = {**state.mr, "sha": state.head}
        return io.BytesIO(json.dumps(value).encode())
    monkeypatch.setattr(review, "open_authenticated", request)
    state.expect = dict(provider="gitlab", provider_instance=INSTANCE, provider_repository_id=5,
                        repo=REPO, pr_number=9, provider_pr_node_id="32")
    return state


def test_publication_reconciles_exact_content_without_duplicate_notes(remote):
    first = review.submit(remote.expect, head=HEAD, verdict="approve", body="Inspected and passed")
    assert first["outcome"] == "engine-recorded"
    assert first == review.submit(remote.expect, head=HEAD, verdict="approve", body="Inspected and passed")
    assert remote.writes == 1
    review.submit(remote.expect, head=HEAD, verdict="approve", body="Additional inspection passed")
    assert remote.writes == 2


def test_changed_head_or_project_cannot_publish(remote):
    remote.head = "b" * 40
    with pytest.raises(RuntimeError, match="head changed"):
        review.submit(remote.expect, head=HEAD, verdict="approve", body="Inspected")
    assert remote.writes == 0
    with pytest.raises(RuntimeError, match="assignment mismatch"):
        review.submit({**remote.expect, "provider_repository_id": 6}, head=HEAD, verdict="approve", body="Inspected")


@pytest.mark.parametrize("mutation", [None, "unmerged", "head", "project", "id"])
def test_saved_delivery_requires_real_same_head_merge(remote, monkeypatch, mutation):
    monkeypatch.setattr(status_gateway_client, "post_self", lambda *args: dict(
        instance=INSTANCE, repository=REPO, project_id=5, token="fixture-token",
        review={"number": 9, "expected_head_sha": HEAD}))
    if mutation == "unmerged":
        remote.mr["state"] = "opened"
    elif mutation == "head":
        remote.head = "c" * 40
    elif mutation == "project":
        remote.mr["source_project_id"] = 6
    elif mutation == "id":
        remote.mr["id"] = 33
    document = {"repository": {key: remote.expect[key] for key in ("repo", "provider", "provider_instance", "provider_repository_id")},
                "subject": {"pr_number": 9, "provider_pr_node_id": "32", "reviewed_head_sha": HEAD}}
    assert review.confirm_merged(document) is (mutation is None)
