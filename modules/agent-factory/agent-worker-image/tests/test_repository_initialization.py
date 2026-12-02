"""Real Git histories for first-run bootstrap, refusal and competing writers."""

import io
import json
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import repository_initialization as initialization
from lib.branch_reconciliation import reconcile_git_branch


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.PIPE).strip()


@pytest.fixture
def empty_repository(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=trunk", str(remote)], check=True, capture_output=True)
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "clone", str(remote), str(workspace)], check=True, capture_output=True)
    git(workspace, "config", "user.name", "ADP Test")
    git(workspace, "config", "user.email", "adp@example.invalid")
    monkeypatch.setattr(initialization, "github_default_branch", lambda *_: "trunk")
    return remote, workspace


def initialize(workspace):
    return initialization.initialize_empty_github_repository(
        workspace, repository="org/project", token="fixture-token", work_branch="agent/issue-1",
    )


def test_empty_origin_gets_verified_default_before_work_branch(empty_repository):
    remote, workspace = empty_repository
    git(workspace, "symbolic-ref", "HEAD", "refs/heads/local-default")
    assert initialize(workspace) == "trunk"
    base = git(remote, "rev-parse", "trunk")
    assert git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/trunk"
    assert git(remote, "ls-tree", "trunk") == ""  # no invented project content
    assert git(workspace, "rev-parse", "origin/trunk") == base
    git(workspace, "checkout", "-b", "agent/issue-1")
    git(workspace, "commit", "--allow-empty", "-m", "WIP")
    git(workspace, "push", "origin", "HEAD:refs/heads/agent/issue-1")
    assert reconcile_git_branch(workspace, base_branch="trunk")["status"] == "up_to_date"
    assert git(remote, "rev-parse", "trunk") == base
    assert initialize(workspace) is None  # idempotent; no new commit/default reset


def test_initialized_repository_is_unchanged_and_needs_no_metadata_read(empty_repository, monkeypatch):
    remote, workspace = empty_repository
    git(workspace, "commit", "--allow-empty", "-m", "Existing repository")
    git(workspace, "push", "origin", "HEAD:refs/heads/trunk")
    before = git(remote, "show-ref")
    monkeypatch.setattr(initialization, "github_default_branch", lambda *_: pytest.fail("unexpected API read"))
    assert initialize(workspace) is None
    assert git(remote, "show-ref") == before


def test_existing_work_branch_as_default_requires_separate_recovery(empty_repository):
    remote, workspace = empty_repository
    git(workspace, "symbolic-ref", "HEAD", "refs/heads/agent/issue-1")
    git(workspace, "commit", "--allow-empty", "-m", "Existing WIP root")
    git(workspace, "push", "origin", "HEAD:refs/heads/agent/issue-1")
    git(remote, "symbolic-ref", "HEAD", "refs/heads/agent/issue-1")
    before = git(remote, "show-ref")
    assert initialize(workspace) is None
    with pytest.raises(RuntimeError, match="must not modify the default branch"):
        reconcile_git_branch(workspace)
    assert git(remote, "show-ref") == before
    assert git(remote, "symbolic-ref", "HEAD") == "refs/heads/agent/issue-1"


@pytest.mark.parametrize("kind", ["branch", "tag"])
def test_missing_default_head_with_existing_remote_refs_is_not_empty(empty_repository, tmp_path, kind):
    remote, workspace = empty_repository
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(remote), str(other)], check=True, capture_output=True)
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.invalid")
    git(other, "commit", "--allow-empty", "-m", "Existing work")
    ref = "refs/heads/existing-work" if kind == "branch" else "refs/tags/existing-release"
    git(other, "push", "origin", f"HEAD:{ref}")
    before = git(remote, "show-ref")
    with pytest.raises(RuntimeError, match="existing work or refs"):
        initialize(workspace)
    assert git(remote, "show-ref") == before


def test_uncommitted_local_work_is_preserved(empty_repository):
    remote, workspace = empty_repository
    (workspace / "precious.txt").write_text("Do not replace")
    with pytest.raises(RuntimeError, match="existing work or refs"):
        initialize(workspace)
    assert (workspace / "precious.txt").read_text() == "Do not replace"
    assert git(remote, "for-each-ref") == ""


@pytest.mark.parametrize("base", ["agent/issue-1", "../unsafe", "", None])
def test_unverified_or_work_branch_default_is_never_pushed(empty_repository, monkeypatch, base):
    remote, workspace = empty_repository
    monkeypatch.setattr(initialization, "github_default_branch", lambda *_: base)
    with pytest.raises(RuntimeError):
        initialize(workspace)
    assert git(remote, "for-each-ref") == ""


def test_metadata_denial_leaves_remote_empty(empty_repository, monkeypatch):
    remote, workspace = empty_repository
    def denied(*_):
        raise RuntimeError("GitHub default-branch read failed (HTTP 403)")
    monkeypatch.setattr(initialization, "github_default_branch", denied)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        initialize(workspace)
    assert git(remote, "for-each-ref") == ""


def test_remote_read_denial_cannot_be_mistaken_for_empty(empty_repository, monkeypatch):
    remote, workspace = empty_repository
    real_run = subprocess.run
    def denied(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 128, "", "private credential-bearing provider error")
        return real_run(command, **kwargs)
    monkeypatch.setattr(subprocess, "run", denied)
    with pytest.raises(RuntimeError, match="ls-remote failed") as error:
        initialize(workspace)
    assert "private credential" not in str(error.value)
    assert git(remote, "for-each-ref") == ""


def test_competing_first_push_is_preserved_without_force(empty_repository, tmp_path, monkeypatch):
    remote, workspace = empty_repository
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(remote), str(other)], check=True, capture_output=True)
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.invalid")
    (other / "precious.txt").write_text("Concurrent work")
    git(other, "add", ".")
    git(other, "commit", "-m", "Concurrent first commit")
    other_head = git(other, "rev-parse", "HEAD")
    real_run = subprocess.run
    def race(command, **kwargs):
        if command[:3] == ["git", "push", "--porcelain"]:
            real_run(["git", "push", "origin", "HEAD:refs/heads/trunk"], cwd=other, check=True, capture_output=True)
        return real_run(command, **kwargs)
    monkeypatch.setattr(subprocess, "run", race)
    with pytest.raises(RuntimeError, match="push failed"):
        initialize(workspace)
    assert git(remote, "rev-parse", "trunk") == other_head
    assert git(remote, "show", "trunk:precious.txt") == "Concurrent work"
    assert git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/trunk"


def test_failed_default_readback_does_not_create_issue_branch(empty_repository, monkeypatch):
    remote, workspace = empty_repository
    answers = iter(["trunk", "different"])
    monkeypatch.setattr(initialization, "github_default_branch", lambda *_: next(answers))
    with pytest.raises(RuntimeError, match="could not be verified"):
        initialize(workspace)
    assert git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/trunk"


def test_concurrent_unexpected_ref_after_push_refuses_launch(empty_repository, monkeypatch):
    remote, workspace = empty_repository
    real_run = subprocess.run
    def race(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[:3] == ["git", "push", "--porcelain"]:
            real_run(["git", "update-ref", "refs/heads/concurrent", "refs/heads/trunk"],
                     cwd=remote, check=True, capture_output=True)
        return result
    monkeypatch.setattr(subprocess, "run", race)
    with pytest.raises(RuntimeError, match="could not be verified"):
        initialize(workspace)
    assert git(remote, "for-each-ref", "--format=%(refname)").splitlines() == [
        "refs/heads/concurrent", "refs/heads/trunk",
    ]


@pytest.mark.parametrize("change", [{"full_name": "elsewhere/project"}, {"default_branch": None},
                                    {"default_branch": ""}, {"archived": True}, {"disabled": True}])
def test_github_metadata_must_describe_the_same_active_repository(monkeypatch, change):
    metadata = {"full_name": "org/project", "default_branch": "release", "archived": False, **change}
    monkeypatch.setattr(initialization, "open_authenticated", lambda *a, **k: io.BytesIO(json.dumps(metadata).encode()))
    with pytest.raises(RuntimeError, match="verified default branch"):
        initialization.github_default_branch("org/project", "fixture")


def test_github_metadata_reads_configured_branch_without_writing_settings(monkeypatch):
    def read(request, **kwargs):
        assert request.get_method() == "GET"
        assert request.full_url == "https://api.github.com/repos/org/project"
        assert kwargs["timeout"] == 15
        return io.BytesIO(b'{"full_name":"Org/Project","default_branch":"release"}')
    monkeypatch.setattr(initialization, "open_authenticated", read)
    assert initialization.github_default_branch("org/project", "fixture") == "release"


def test_provider_http_error_is_sanitized(monkeypatch):
    def deny(*a, **k):
        raise HTTPError("https://api.github.com/repos/org/project", 403, "private provider detail", {}, None)
    monkeypatch.setattr(initialization, "open_authenticated", deny)
    with pytest.raises(RuntimeError, match=r"GitHub default-branch read failed \(HTTP 403\)") as error:
        initialization.github_default_branch("org/project", "fixture")
    assert "private provider" not in str(error.value)
