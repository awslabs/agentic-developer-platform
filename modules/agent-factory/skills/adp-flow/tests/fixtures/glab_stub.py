#!/usr/bin/env python3
"""Persistent fake GitLab, with distinct global IDs and project-local IIDs."""

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

path = Path(os.environ["FLOW_GLAB_STATE"])
state = json.loads(path.read_text())
args = sys.argv[1:]
assert not any(key in os.environ for key in ("GITLAB_TOKEN", "CI_JOB_TOKEN", "GITLAB_HOST", "GLAB_API_HOST"))
assert Path.cwd() == Path("/")


def save():
    path.write_text(json.dumps(state))


def fail(code):
    print(f"HTTP {code}: private credential diagnostic must not escape", file=sys.stderr)
    save()
    sys.exit(1)


if args[:2] == ["config", "get"]:
    key = args[2]
    assert args[3:] == ["--host", "gitlab.example.com"]
    print(state.get("config", {}).get(key, {"api_host": "gitlab.example.com", "api_protocol": "https", "subfolder": "gitlab"}[key]))
    sys.exit(0)

assert args[:3] == ["api", "--hostname", "gitlab.example.com"]
endpoint = urlsplit(args[3])
parts = endpoint.path.split("/")
query = parse_qs(endpoint.query)
method = args[args.index("--method") + 1]
body = json.load(sys.stdin) if "--input" in args else None
state.setdefault("requests", []).append({"path": endpoint.path, "query": query, "method": method, "body": body})
project_id = int(parts[1])
repo = state["projects"][str(project_id)]
if len(parts) == 2:
    result = {"id": project_id, "path_with_namespace": repo, "web_url": f"https://gitlab.example.com/gitlab/{repo}"}
    result.update(state.get("metadata_override", {}))
elif parts[-1] == "links":
    if state.get("links_denied"):
        fail(403)
    links = state.setdefault("links", {}).setdefault(f"{project_id}/{parts[3]}", [])
    if method == "POST":
        links.append({"project_id": body["target_project_id"], "iid": body["target_issue_iid"]})
        result = {}
    else:
        result = links
elif len(parts) == 4:
    result = next(issue for issue in state["issues"] if issue["project_id"] == project_id and issue["iid"] == int(parts[3]))
elif method == "GET":
    assert query["state"] == ["all"] and query["scope"] == ["all"] and query["in"] == ["title"]
    result = [issue for issue in state["issues"] if issue["project_id"] == project_id and query["search"][0] in issue["title"]]
    if state.get("hide_created"):
        result = [issue for issue in result if not issue.get("created_by_stub")]
    page = int(query["page"][0])
    result = result[(page - 1) * 100:page * 100]
else:
    assert method == "POST" and set(body) == {"title", "description"}
    if state.pop("reject_create_once", False):
        fail(401)
    iid = max((issue["iid"] for issue in state["issues"] if issue["project_id"] == project_id), default=0) + 1
    result = {"id": 5000 + len(state["issues"]), "iid": iid, "project_id": project_id,
              "title": body["title"], "description": body["description"], "created_by_stub": True,
              "created_at": "2026-11-17T12:00:00Z", "web_url": f"https://gitlab.example.com/gitlab/{repo}/-/issues/{iid}"}
    state["issues"].append(result)
    if state.pop("lose_create_response", False):
        fail(502)
save()
print(json.dumps(result))
