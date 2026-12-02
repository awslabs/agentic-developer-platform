"""Publish an approved backlog, recording each issue before attempting the next."""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bindings import context, verify_ledger_context
from gitlab import GitLab, GitLabError
from gitlab_repositories import verify as verify_gitlab


def gh(*args: str) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=True)
    return result.stdout.strip()


def save(path: Path, ledger: dict) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def ordered_issues(draft: dict) -> list[dict]:
    items = draft["issues"]
    by_alias = {item["alias"]: item for item in items}
    if len(by_alias) != len(items) or sum(item["kind"] == "epic" for item in items) != 1:
        raise ValueError("backlog must contain unique aliases and exactly one epic")
    result = [item for item in items if item["kind"] == "epic"]
    waiting = {item["alias"] for item in items if item["kind"] == "story"}
    while waiting:
        ready = [item for item in items if item["alias"] in waiting and
                 all(dependency in {entry["alias"] for entry in result} for dependency in item.get("depends_on", []))]
        if not ready:
            raise ValueError("story dependencies are missing or cyclic")
        result.extend(ready)
        waiting.difference_update(item["alias"] for item in ready)
    result.extend(item for item in items if item["kind"] == "eval")
    if len(result) != len(items):
        raise ValueError("backlog contains an unknown issue kind")
    home = result[0]["repository"]
    if any(item["repository"] != home for item in result if item["kind"] == "eval"):
        raise ValueError("evaluation issues must live in the delivery home")
    return result


def issue_node(repo: str, number: int) -> str:
    return gh("api", f"repos/{repo}/issues/{number}", "--jq", ".node_id")


def publish_issue(item: dict) -> dict:
    repo, title = item["repository"], item["title"]
    matches = json.loads(gh("issue", "list", "--repo", repo, "--state", "all", "--search",
                            f'in:title "{title}"', "--limit", "1000", "--json", "number,title,url"))
    exact = [issue for issue in matches if issue["title"] == title]
    if len(exact) > 1:
        raise ValueError(f"multiple issues named {title!r} in {repo}; choose one before publishing")
    if exact:
        number, url = exact[0]["number"], exact[0]["url"]
        created_at = None
    else:
        url = gh("issue", "create", "--repo", repo, "--title", title, "--body", item["body"])
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {"repository": repo, "title": title, "number": number,
            "url": url, "created_at": created_at, "linked": False}


def link_child(parent: str, child: str) -> bool:
    query = "mutation($parent:ID!,$child:ID!){addSubIssue(input:{issueId:$parent,subIssueId:$child}){issue{id}}}"
    read = "query($parent:ID!){node(id:$parent){...on Issue{subIssues(first:100){nodes{id}}}}}"
    try:
        gh("api", "graphql", "-f", f"query={query}", "-f", f"parent={parent}", "-f", f"child={child}")
        response = json.loads(gh("api", "graphql", "-f", f"query={read}", "-f", f"parent={parent}"))
        return any(node["id"] == child for node in response["data"]["node"]["subIssues"]["nodes"])
    except (subprocess.CalledProcessError, KeyError, ValueError) as error:
        print(f"non-blocking sub-issue link failure for {child}: {error}", file=sys.stderr)
        return False


def publish(directory: Path) -> dict:
    draft = json.loads((directory / "backlog.json").read_text(encoding="utf-8"))
    items = ordered_issues(draft)
    ledger_path = directory / "story-mapping.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {"issues": {}}
    facts_path = directory / "facts.json"
    facts = json.loads(facts_path.read_text(encoding="utf-8")) if facts_path.exists() else None
    if facts:
        expected = context(facts, [item["repository"] for item in items])
        if items[0]["repository"] != facts["home_repository"]:
            raise ValueError("epic must be published in the verified delivery home")
        if ledger.get("context"):
            verify_ledger_context(ledger, expected)
        provider = next(iter(expected["repositories"].values()))["repository_connection"]["provider"]
        if provider == "gitlab":
            return publish_gitlab(items, ledger, ledger_path, facts, expected)
        ledger["context"] = expected
    elif ledger.get("context"):
        raise ValueError("facts.json is required to resume this publication")
    for item in items:
        alias = item["alias"]
        existing = ledger["issues"].get(alias)
        if existing:
            if (existing["repository"], existing["title"]) != (item["repository"], item["title"]):
                raise ValueError(f"issue {alias} ledger repository or title conflicts with backlog")
        else:
            ledger["issues"][alias] = publish_issue(item)
            save(ledger_path, ledger)
        entry = ledger["issues"][alias]
        if not entry.get("node_id"):
            entry["node_id"] = issue_node(entry["repository"], entry["number"])
            save(ledger_path, ledger)
    parent = ledger["issues"][items[0]["alias"]]["node_id"]
    for item in items[1:]:
        entry = ledger["issues"][item["alias"]]
        if not entry["linked"]:
            entry["linked"] = link_child(parent, entry["node_id"])
            save(ledger_path, ledger)
    return ledger


def publish_gitlab(items: list[dict], ledger: dict, path: Path, facts: dict, expected: dict) -> dict:
    if ledger.get("issues") and not ledger.get("context"):
        raise ValueError("GitLab ledger has no verified publication context; do not reuse GitHub issue numbers")
    pending = ledger.get("pending_create")
    if pending and not any(pending == {"alias": item["alias"], "repository": item["repository"], "title": item["title"]}
                           for item in items):
        raise ValueError("backlog changed while a GitLab create outcome is unknown; reconcile pending_create first")
    # Check every target and authored body before the first issue write.
    verify_gitlab(facts, expected["repositories"])
    instance = next(iter(expected["repositories"].values()))["repository_connection"]["instance"]
    client = GitLab(instance)
    for repo, binding in expected["repositories"].items():
        client.verify_project(repo, binding["provider_repository_id"])
    for item in items:
        if re.search(r"(?m)^\s*/[a-zA-Z]|@[A-Za-z0-9_]", item["body"] + "\n" + item["title"]):
            raise ValueError("GitLab backlog must contain no mentions or quick actions")
        existing = ledger["issues"].get(item["alias"])
        if existing and (existing["repository"], existing["title"], existing.get("repository_connection")) != (
                item["repository"], item["title"], expected["repositories"][item["repository"]]["repository_connection"]):
            raise ValueError(f"issue {item['alias']} ledger conflicts with backlog or binding")
    ledger["context"] = expected
    save(path, ledger)
    for item in items:
        alias = item["alias"]
        project_id = expected["repositories"][item["repository"]]["provider_repository_id"]
        endpoint = f"projects/{project_id}/issues"
        if alias in ledger["issues"]:
            entry = ledger["issues"][alias]
            client.issue_entry(client.api(f"{endpoint}/{entry['number']}"), item, project_id, created=False)
            continue
        matches = [issue for issue in client.pages(endpoint, state="all", scope="all", search=item["title"], **{"in": "title"})
                   if issue["title"] == item["title"]]
        if len(matches) > 1:
            raise ValueError(f"multiple issues named {item['title']!r}; resolve before publishing")
        if ledger.get("pending_create") and ledger["pending_create"]["alias"] != alias:
            raise ValueError("reconcile pending_create before publishing another issue")
        if matches:
            entry = client.issue_entry(matches[0], item, project_id, created=False)
        else:
            if ledger.get("pending_create"):
                raise ValueError("previous GitLab create outcome is unknown; inspect that project and reconcile pending_create before retrying")
            body = item["body"]
            if item["kind"] != "epic":
                epic_url = ledger["issues"][items[0]["alias"]]["url"]
                body = body.replace("{{epic_url}}", epic_url)
                if epic_url not in body:
                    body += f"\n\nEpic: {epic_url}\n"
            if item["kind"] == "story" and len(body.encode("utf-8")) > 8192:
                raise ValueError("GitLab story body exceeds 8 KiB including its epic reference")
            ledger["pending_create"] = {"alias": alias, "repository": item["repository"], "title": item["title"]}
            save(path, ledger)
            try:
                issue = client.api(endpoint, body={"title": item["title"], "description": body})
            except GitLabError as error:
                # A definite rejection can be retried after its cause is fixed. A
                # timeout or server error may have committed and keeps the journal.
                if error.status in {400, 401, 403, 404, 405, 409, 422, 429}:
                    ledger.pop("pending_create", None)
                    save(path, ledger)
                raise
            entry = client.issue_entry(issue, item, project_id, created=True)
        ledger["issues"][alias] = entry
        ledger.pop("pending_create", None)
        save(path, ledger)
    parent = ledger["issues"][items[0]["alias"]]
    for item in items[1:]:
        entry = ledger["issues"][item["alias"]]
        try:
            entry["linked"] = client.link(parent, entry)
            entry["link_type"] = "relates_to"
            if not entry["linked"]:
                print(f"GitLab related-issue link not confirmed for {item['alias']}", file=sys.stderr)
        except (ValueError, subprocess.TimeoutExpired):
            entry["linked"] = False
            print(f"non-blocking GitLab related-issue link failure for {item['alias']}", file=sys.stderr)
        save(path, ledger)
    return ledger


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    try:
        publish(arguments.directory)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"publish: {error}\n")
