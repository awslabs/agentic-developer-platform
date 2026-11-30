import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib.gitlab_checkout import credential, prepare


def test_git_credential_is_limited_to_exact_product_remote(tmp_path):
    path = tmp_path / "token"
    path.write_text("scoped-fixture-token")
    env = {"ADP_GITLAB_INSTANCE": "https://adp.example/gitlab", "TARGET_REPO": "tenant/product/repo", "ADP_GITLAB_TOKEN_FILE": str(path)}
    fields = {"protocol": "https", "host": "adp.example", "path": "gitlab/tenant/product/repo.git"}
    assert credential(fields, env) == "scoped-fixture-token"
    for change in ({"protocol": "http"}, {"host": "elsewhere.example"}, {"path": "gitlab/other/product/repo.git"}, {"path": ""}):
        assert credential(fields | change, env) is None


def test_cross_product_session_is_rejected_before_token_file_or_clone(tmp_path):
    envelope = {"product_id": "product-a", "project_id": "project-a", "source_ref": {"repo": "tenant/product/repo", "issue": 12}}
    session = {"instance": "https://adp.example/gitlab", "repository": "tenant/product/repo", "issue": 12,
               "product_id": "product-b", "adp_project_id": "project-a", "token": "must-not-be-written"}
    with pytest.raises(RuntimeError, match="does not match"):
        prepare(session, envelope, tmp_path / "repo", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_engine_run_ids_produce_valid_stable_distinct_git_branches(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    real_run = subprocess.run
    envelope = {"product_id": "product", "project_id": "project", "persona": "agent-codex-developer",
                "channel": "orchestration", "source_ref": {"repo": "tenant/product/repo", "issue": 16}}
    session = {"instance": "https://adp.example/gitlab", "repository": "tenant/product/repo", "issue": 16,
               "product_id": "product", "adp_project_id": "project", "project_id": 5, "token": "fixture",
               "default_branch": "main", "persona": "agent-codex-developer"}
    branches = []
    def run(args, **kwargs):
        if args[:3] == ["git", "checkout", "-b"]:
            branches.append(args[3])
            real_run(["git", "check-ref-format", "--branch", args[3]], check=True, capture_output=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    ids = ["orch:d97caac5-0c09-55e9-a0e0-cc88fc681bfd", "orch:d97caac5-another-run"]
    for message_id in [ids[0], ids[0], ids[1]]:
        prepare(session, envelope | {"message_id": message_id}, tmp_path / "repo", tmp_path)
    assert branches[0] == branches[1]
    assert branches[0] != branches[2]
    assert all(branch.startswith("agent/codex-issue-16-") for branch in branches)


def test_reviewer_checks_out_only_the_gateway_bound_mr_head(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import subprocess

    envelope = {"product_id": "product", "project_id": "project", "persona": "agent-codex-reviewer", "message_id": "run",
                "source_ref": {"repo": "tenant/product/repo", "issue": 12, "pr": 12}}
    session = {"instance": "https://adp.example/gitlab", "repository": "tenant/product/repo", "issue": 12,
               "product_id": "product", "adp_project_id": "project", "project_id": 5, "token": "fixture",
               "default_branch": "main", "target_kind": "merge_request", "persona": "agent-codex-reviewer",
               "review": {"number": 12, "head_ref": "agent/codex-issue-3-run", "expected_head_sha": "a" * 40}}
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        return SimpleNamespace(returncode=0, stdout="b" * 40 if "rev-parse" in args else "", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="MR changed"):
        prepare(session, envelope, tmp_path / 'repo', tmp_path)
    assert any(args[-4:] == ['checkout', '-B', 'agent/codex-issue-3-run', 'origin/agent/codex-issue-3-run'] for args in commands)


@pytest.mark.parametrize("changed", [False, True])
def test_flow_developer_retains_its_existing_mr(tmp_path, monkeypatch, changed):
    from types import SimpleNamespace
    import subprocess

    envelope = {"product_id": "product", "project_id": "project", "persona": "agent-codex-developer", "message_id": "run",
                "channel": "orchestration", "source_ref": {"repo": "tenant/product/repo", "issue": 3},
                "bound_pull_request": {"pr_number": 12, "head_sha": "a" * 40, "provider": "gitlab", "provider_instance": "https://adp.example/gitlab"}}
    session = {"instance": "https://adp.example/gitlab", "repository": "tenant/product/repo", "issue": 3,
               "product_id": "product", "adp_project_id": "project", "project_id": 5, "token": "fixture",
               "default_branch": "main", "persona": "agent-codex-developer",
               "implementation": {"number": 12, "head_ref": "agent/codex-issue-3-prior", "expected_head_sha": "a" * 40}}
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        return SimpleNamespace(returncode=0, stdout=("b" if changed else "a") * 40 if "rev-parse" in args else "", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    if changed:
        with pytest.raises(RuntimeError, match="MR changed"):
            prepare(session, envelope, tmp_path / "repo", tmp_path)
    else:
        assert prepare(session, envelope, tmp_path / "repo", tmp_path)["ADP_REPOSITORY_PROVIDER"] == "gitlab"
    assert ["git", "checkout", "-B", "agent/codex-issue-3-prior", "origin/agent/codex-issue-3-prior"] in commands
    assert not any("-b" in command for command in commands)


def test_aidlc_resumes_same_branch_across_human_approval_invocations(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    envelope = {'product_id': 'product', 'project_id': 'project', 'persona': 'aidlc',
                'source_ref': {'repo': 'group/planning', 'issue': 7}}
    session = {'instance': 'https://gitlab.example', 'repository': 'group/planning', 'issue': 7,
               'product_id': 'product', 'adp_project_id': 'project', 'project_id': 1,
               'token': 'fixture', 'default_branch': 'main', 'persona': 'aidlc'}
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        return SimpleNamespace(returncode=0, stdout='origin/agent/aidlc-issue-7' if 'branch' in args else '')
    monkeypatch.setattr(subprocess, 'run', run)
    for message_id in ('first', 'human-approval'):
        prepare(session, {**envelope, 'message_id': message_id}, tmp_path / 'repo', tmp_path)
    assert commands.count(['git', 'checkout', '-b', 'agent/aidlc-issue-7', 'origin/agent/aidlc-issue-7']) == 2


@pytest.mark.parametrize("initialized", [True, False])
@pytest.mark.parametrize("persona", ["aidlc", "agent-codex-developer"])
def test_gitlab_uses_native_initialized_base_without_publishing_default_or_work_refs(tmp_path, monkeypatch, initialized, persona):
    """Native provisioning seeds README; the Developer bot never repairs defaults."""
    import subprocess

    real_run = subprocess.run
    remote, seed, workspace = (tmp_path / name for name in ("remote.git", "seed", "workspace"))
    def git(root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.PIPE).strip()
    real_run(["git", "init", "--bare", "--initial-branch=trunk", str(remote)], check=True, capture_output=True)
    real_run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
    if initialized:
        git(seed, "config", "user.name", "Test")
        git(seed, "config", "user.email", "test@example.invalid")
        (seed / "README.md").write_text("Native Product repository\n")
        git(seed, "add", ".")
        git(seed, "commit", "-m", "Initialize native Product repository")
        git(seed, "push", "origin", "trunk")
    before = git(remote, "for-each-ref", "--format=%(refname) %(objectname)")
    def local_clone(command, **kwargs):
        if command[:2] == ["git", "clone"]:
            assert command[-2] == "https://gitlab.example/group/product.git"
            command = ["git", "clone", "--", str(remote), "."]
        return real_run(command, **kwargs)
    monkeypatch.setattr(subprocess, "run", local_clone)
    envelope = {"product_id": "product", "project_id": "project", "persona": persona,
                "message_id": "first-run", "source_ref": {"repo": "group/product", "issue": 7}}
    session = {"instance": "https://gitlab.example", "repository": "group/product", "issue": 7,
               "product_id": "product", "adp_project_id": "project", "project_id": 1,
               "token": "fixture", "default_branch": "trunk", "persona": persona}
    if initialized:
        env = prepare(session, envelope, workspace, tmp_path)
        assert env["ADP_GITLAB_DEFAULT_BRANCH"] == "trunk"
        assert git(workspace, "branch", "--show-current").startswith("agent/")
        assert (workspace / "README.md").read_text() == "Native Product repository\n"
    else:
        with pytest.raises(RuntimeError, match="checkout operation checkout failed"):
            prepare(session, envelope, workspace, tmp_path)
    assert git(remote, "for-each-ref", "--format=%(refname) %(objectname)") == before
