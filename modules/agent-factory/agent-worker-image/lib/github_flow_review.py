"""Publish the shared App's durable verdict without claiming formal self-approval."""

from __future__ import annotations

import hashlib
import json
import os
import re

from adp_review import client as reviews
from adp_review.client import ReviewError

from lib.review_result import contract_models


def submit(expect, *, head, verdict, body, token):
    """Called only after GitHub explicitly refused a protected run's self-review.

    The gateway independently verifies App identity and every assignment binding.
    Provider reads on both sides of publication establish the actual PR head;
    repeating this call reuses identical native bytes, never an unrelated comment.
    """
    repo, number = expect.get("repo"), expect.get("pr_number")
    run_id = os.environ.get("ADP_MESSAGE_ID")
    if (
        expect.get("provider", "github") != "github"
        or not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        or any(part in {".", ".."} for part in repo.split("/"))
        or type(number) is not int or number < 1
        or type(expect.get("provider_repository_id")) is not int
        or not expect.get("provider_pr_node_id")
        or not run_id or run_id == expect.get("author_run_id")
        or os.environ.get("ADP_AGENT_AUTHORITY_ENABLED") != "true"
        or os.environ.get("ADP_TENANT_ID") != expect.get("org_id")
        or not re.fullmatch(r"[a-f0-9]{40}", head)
        or verdict not in {"approve", "request-changes"}
    ):
        raise ReviewError("GitHub engine review assignment mismatch")
    models = contract_models()
    if models is None:
        raise ReviewError("GitHub engine review contract unavailable")
    binding = dict(repository_id=expect["provider_repository_id"], pr_node_id=expect["provider_pr_node_id"],
                   pr_number=number, reviewer_run_id=run_id, head_sha=head, verdict=verdict)
    text = models.github_engine_review_body(body=body, **binding)
    if len(text.encode()) > 60000:
        raise ReviewError("GitHub engine review publication exceeds its bound")
    marker = "<!-- adp-flow-review:" + models.github_engine_review_marker(**binding) + " -->"
    token = token or reviews._github_token()
    root = f"/repos/{repo}"

    def api(method, path, data=None):
        status, raw = reviews._api(method, root + path, data, token)
        try:
            if not 200 <= status < 300 or len(raw.encode()) > 4 * 1024 * 1024:
                raise ValueError()
            return json.loads(raw)
        except (TypeError, ValueError):
            raise ReviewError("GitHub engine review publication unavailable") from None

    def pull():
        pr = api("GET", f"/pulls/{number}")
        if not isinstance(pr, dict):
            raise ReviewError("GitHub engine review PR identity unavailable")
        repository = (pr.get("base") or {}).get("repo") or {}
        if (
            pr.get("number") != number or pr.get("node_id") != expect["provider_pr_node_id"]
            or repository.get("id") != expect["provider_repository_id"]
            or repository.get("full_name", "").casefold() != repo.casefold()
            or (pr.get("head") or {}).get("sha") != head
            or (pr.get("user") or {}).get("type") != "Bot"
            or type((pr.get("user") or {}).get("id")) is not int
        ):
            raise ReviewError("GitHub engine review PR identity changed")
        return pr

    before = pull()
    found = None
    for page in range(1, 11):
        comments = api("GET", f"/issues/{number}/comments?per_page=100&page={page}")
        if not isinstance(comments, list) or len(comments) > 100:
            raise ReviewError("GitHub engine review comment inventory unavailable")
        for comment in comments:
            if not isinstance(comment, dict):
                raise ReviewError("GitHub engine review comment inventory unavailable")
            if marker in str(comment.get("body", "")):
                if found is not None or comment.get("body") != text:
                    raise ReviewError("GitHub engine review publication conflict")
                found = comment
        if len(comments) < 100:
            break
    else:
        raise ReviewError("GitHub engine review comment inventory incomplete")
    comment = found or api("POST", f"/issues/{number}/comments", {"body": text})
    if (
        not isinstance(comment, dict) or type(comment.get("id")) is not int or comment["id"] < 1 or comment.get("body") != text
        or (comment.get("user") or {}).get("id") != before["user"]["id"]
        or (comment.get("user") or {}).get("type") != "Bot"
        or type((comment.get("performed_via_github_app") or {}).get("id")) is not int
    ):
        raise ReviewError("GitHub engine review publication unverifiable")
    after = pull()
    if after["user"]["id"] != before["user"]["id"]:
        raise ReviewError("GitHub engine review author changed")
    return {
        "provider": "github", "outcome": "engine-recorded", "engine_verdict_recorded": True,
        "verdict_recorded": False, "refusal_reason": "self_review",
        "commit_id": after["head"]["sha"], "url": f"github-comment:{number}:{comment['id']}",
        "content_sha256": hashlib.sha256(comment["body"].encode()).hexdigest(),
    }
