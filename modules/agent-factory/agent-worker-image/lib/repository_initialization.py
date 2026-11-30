"""Give a genuinely empty repository its intended base before a work branch."""

import json
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request

from lib.authenticated_http import open_authenticated


def github_default_branch(repository, token):
    """Read GitHub's configured default; never guess from local Git defaults."""
    if not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise RuntimeError("Invalid GitHub repository identity")
    request = Request(
        f"https://api.github.com/repos/{quote(repository, safe='/')}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    try:
        with open_authenticated(request, timeout=15) as response:
            metadata = json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"GitHub default-branch read failed (HTTP {exc.code})") from None
    except Exception:
        raise RuntimeError("GitHub default-branch read failed") from None
    if (not isinstance(metadata, dict)
            or str(metadata.get("full_name", "")).casefold() != repository.casefold()
            or metadata.get("archived") or metadata.get("disabled")
            or not isinstance(metadata.get("default_branch"), str)
            or not metadata["default_branch"]):
        raise RuntimeError("GitHub repository has no verified default branch")
    return metadata["default_branch"]


def initialize_empty_github_repository(workspace, *, repository, token, work_branch):
    """Return the new base name, or None for an already initialized clone.

    This uses the same contents-write credential as the subsequent work-branch
    push. It never changes repository settings, overwrites a branch, or repairs
    an existing repository whose default HEAD is missing. Failures stop startup
    before publishing the per-issue WIP branch.
    """
    def git(*args, check=True):
        result = subprocess.run(["git", *args], cwd=workspace, capture_output=True,
                                text=True, timeout=120)
        if check and result.returncode:
            # Provider stderr can contain credential-bearing URLs or responses.
            raise RuntimeError(f"Repository initialization {args[0]} failed (exit {result.returncode})")
        return result

    head = git("rev-parse", "--verify", "--quiet", "HEAD", check=False)
    if head.returncode == 0:
        return None
    if head.returncode != 1:
        raise RuntimeError("Cannot verify whether repository HEAD is unborn")
    git("symbolic-ref", "--quiet", "HEAD")
    if (git("for-each-ref", "--format=%(refname)").stdout.strip()
            or git("status", "--porcelain", "--untracked-files=all").stdout.strip()
            or git("ls-remote", "--refs", "origin").stdout.strip()):
        raise RuntimeError("Repository has existing work or refs; empty-repository initialization refused")
    base = github_default_branch(repository, token)
    if not isinstance(base, str) or not base:
        raise RuntimeError("GitHub repository has no verified default branch")
    git("check-ref-format", f"refs/heads/{base}")
    if base == work_branch:
        raise RuntimeError("Repository default branch must differ from the agent work branch")

    # Only this proven-unborn local HEAD is renamed. The initial empty commit
    # supplies a base for the agent's future PR without inventing project files.
    git("symbolic-ref", "HEAD", f"refs/heads/{base}")
    git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-m", "Initialize repository for ADP")
    revision = git("rev-parse", "HEAD").stdout.strip()
    if git("ls-remote", "--refs", "origin").stdout.strip():
        raise RuntimeError("Repository gained refs during initialization; no base was pushed")
    # No force/lease override: this parentless commit cannot fast-forward over
    # another writer's distinct commit if the initially empty remote changed.
    git("push", "--porcelain", "origin", f"HEAD:refs/heads/{base}")
    remote = git("ls-remote", "--refs", "origin").stdout.split()
    if remote != [revision, f"refs/heads/{base}"] or github_default_branch(repository, token) != base:
        raise RuntimeError("Initialized repository default branch could not be verified; no work branch was pushed")
    git("fetch", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}")
    return base
