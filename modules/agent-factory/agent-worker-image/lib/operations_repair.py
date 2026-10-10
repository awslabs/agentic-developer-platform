"""Operations repair tools over the existing workspace and mediated GitHub client."""
import json
import os
import sys
from pathlib import Path

from lib import mediated_github as github
from lib.codex_workspace import CodexWorkspace, WorkspaceError


def invoke(name, args):
    if os.getenv("ADP_ENGINE_OPERATIONS_STORY") != "true" or os.getenv("AGENT_TYPE") not in {"operations", "agent-codex-operations"}:
        raise github.MediatedRefused("not an operations story")
    root = Path(os.environ["WORK_DIR"])
    # Authorize through the live gateway before local tools too. Never mint tokens.
    state = github.read_repository()["repository"]
    workspace = CodexWorkspace(root, provider="github", repository=state["repository"],
                               source_revision=state["default_branch_head"])
    if name == "repair_read":
        return workspace.read_file(**args)
    if name == "repair_files":
        return workspace.list_files(**args)
    if name == "repair_write":
        return workspace.write_file(**args)
    if name == "repair_publish":
        # A repeated call after a lost response can reuse the confirmed local receipt.
        _, base, _ = github._publication_base(str(root))
        changes = github.collect_changes(str(root), base=base)
        if changes:
            published = github._request({"operation": "publish_commit", "message": args["title"],
                "expected_head": state["branch_head"], "changes": [change.payload() for change in changes]})
            github._record_publication(github._publication_state_path(str(root)), head=published["commit_sha"],
                                       tree=github._git(str(root), "write-tree").strip())
        pull = github.upsert_pull_request(title=args["title"], body=args["body"])
        return {"pull_request": pull}
    if name == "repair_status":
        return github._request({"operation": "read_repository", "pull_number": args["pull_number"]})
    if name == "repair_merge":
        return github._request({"operation": "merge_pull_request", **args})
    raise github.MediatedRefused("unknown repair tool")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("one repair tool is required")
    body = sys.stdin.read(65537)
    if len(body.encode()) > 65536:
        raise SystemExit("repair input exceeds bound")
    try:
        result = invoke(sys.argv[1], json.loads(body))
    except (WorkspaceError, github.MediatedRefused, github.MediatedConflict, FileNotFoundError, FileExistsError) as exc:
        result = {"error": str(exc)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
