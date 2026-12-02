"""Publish an independent flow review as an explicitly head-bound GitLab note."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.request import Request

from lib.authenticated_http import open_authenticated


def confirm_merged(document):
    """Reconcile a saved reviewer delivery using fresh protected credentials."""
    from lib.status_gateway_client import post_self

    session = post_self("/gitlab/session", {})
    repository, subject = document["repository"], document["subject"]
    review = session.get("review") or {}
    if (repository.get("provider") != "gitlab" or repository.get("provider_instance") != session["instance"]
            or repository.get("repo") != session["repository"] or repository.get("provider_repository_id") != session["project_id"]
            or subject["pr_number"] != review.get("number") or subject["reviewed_head_sha"] != review.get("expected_head_sha")):
        raise RuntimeError("GitLab saved review scope changed")
    request = Request(f"{session['instance']}/api/v4/projects/{session['project_id']}/merge_requests/{subject['pr_number']}",
                      headers={"PRIVATE-TOKEN": session["token"]})
    try:
        with open_authenticated(request, timeout=20) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError()
            mr = json.loads(raw)
        return (mr.get("state") == "merged" and mr.get("sha") == subject["reviewed_head_sha"]
                and str(mr.get("id")) == subject["provider_pr_node_id"] and mr.get("iid") == subject["pr_number"]
                and all(mr.get(k) == session["project_id"] for k in ("project_id", "source_project_id", "target_project_id"))
                and bool(re.fullmatch(r"[a-f0-9]{40}", mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or "")))
    except Exception:
        raise RuntimeError("GitLab saved review merge verification unavailable") from None


def submit(expect, *, head, verdict, body):
    instance = os.environ["ADP_GITLAB_INSTANCE"]
    project = int(os.environ["ADP_GITLAB_PROJECT_ID"])
    run_id = os.environ["ADP_MESSAGE_ID"]
    number = expect["pr_number"]
    if (expect.get("provider") != "gitlab" or expect.get("provider_instance") != instance
            or expect.get("provider_repository_id") != project or expect.get("repo") != os.environ.get("TARGET_REPO")
            or type(number) is not int or number < 1 or not re.fullmatch(r"[a-f0-9]{40}", head)
            or verdict not in {"approve", "request-changes", "incomplete"}):
        raise RuntimeError("GitLab flow review assignment mismatch")
    root = f"{instance}/api/v4/projects/{project}/merge_requests/{number}"
    token = Path(os.environ["ADP_GITLAB_TOKEN_FILE"]).read_text().strip()

    def api(path, data=None):
        try:
            request = Request(root + path, data=json.dumps(data).encode() if data is not None else None,
                              headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"},
                              method="POST" if data is not None else "GET")
            with open_authenticated(request, timeout=20) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError()
                return json.loads(raw)
        except Exception:
            raise RuntimeError("GitLab flow review publication unavailable") from None

    mr = api("")
    if (str(mr.get("id")) != expect.get("provider_pr_node_id") or mr.get("iid") != number
            or mr.get("sha") != head or mr.get("project_id") != project):
        raise RuntimeError("GitLab review head changed before publication")
    marker = "<!-- adp-flow-review:" + hashlib.sha256(json.dumps([run_id, head, verdict], separators=(",", ":")).encode()).hexdigest() + " -->"
    replay = "<!-- adp-flow-review-content:" + hashlib.sha256(body.encode()).hexdigest() + " -->"
    text = (f"{marker}\n{replay}\n{body}\n\nEngine verdict: {verdict}. Reviewed head: `{head}`. "
            "This independent engine review does not grant a GitLab user approval; native merge rules still apply.")
    found = None
    for page in range(1, 21):
        notes = api(f"/notes?per_page=100&page={page}")
        if not isinstance(notes, list) or len(notes) > 100:
            raise RuntimeError("GitLab review note inventory unavailable")
        for note in notes:
            if marker in note.get("body", "") and replay in note.get("body", ""):
                if found is not None or note.get("body") != text:
                    raise RuntimeError("GitLab flow review publication conflict")
                found = note
        if len(notes) < 100:
            break
    else:
        raise RuntimeError("GitLab review note inventory incomplete")
    note = found or api("/notes", {"body": text})
    if type(note.get("id")) is not int or note["id"] < 1 or note.get("body") != text:
        raise RuntimeError("GitLab review note response unverifiable")
    if api("").get("sha") != head:
        raise RuntimeError("GitLab review head moved during publication")
    return {"provider": "gitlab", "outcome": "engine-recorded", "verdict_recorded": True,
            "commit_id": head, "url": f"gitlab-note:{number}:{note['id']}"}
