"""Exercise protected RC selection with real independent main and candidate commits."""

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/gitlab-reviewed-source.py"
spec = importlib.util.spec_from_file_location("gitlab_reviewed_source", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    remote, checkout = tmp_path / "origin.git", tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--initial-branch=main", str(checkout)], check=True, capture_output=True)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=checkout, stderr=subprocess.DEVNULL, text=True).strip()

    git("config", "user.name", "Source Guard Test")
    git("config", "user.email", "source-guard@example.invalid")
    verifier = checkout / ".github/scripts/gitlab-reviewed-source.py"
    verifier.parent.mkdir(parents=True)
    verifier.write_text(SCRIPT.read_text())
    git("add", ".")
    git("commit", "-m", "maintained definition")
    definition = git("rev-parse", "HEAD")
    git("checkout", "-b", "candidate")
    marker = tmp_path / "untrusted-verifier-executed"
    verifier.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    git("add", ".")
    git("commit", "-m", "candidate with untrusted verifier")
    source = git("rev-parse", "HEAD")
    git("remote", "add", "origin", str(remote))
    git("push", "origin", "main")
    git("fetch", "origin", "main")
    tag = "v2030.01.01-rc.1"
    git("tag", "-a", tag, "-m", "reviewed RC")
    git("push", "origin", "refs/tags/" + tag)
    monkeypatch.chdir(checkout)
    digest = "b" * 64
    binding = {"schema_version": 1, "repository": "aws-e/adp", "repository_id": 123,
               "environment": "dev", "account_id": "123456789012", "region": "us-east-1",
               "source_revision": source, "definition_revision": definition,
               "release_tag": tag, "expires_at": "2100-01-01T00:00:00Z",
               "workflow_contracts": {workflow: digest for workflow in guard.WORKFLOWS}}
    env = {**os.environ, "ACCEPTED_REVISION": source, "APPROVED_REVISION": source,
           "ACCEPTED_DEFINITION": definition, "WORKFLOW_REVISION": definition,
           "ACCEPTED_DIGEST": digest, "PROTECTED_DIGEST": digest,
           "REQUESTED_REGION": "us-east-1", "PROTECTED_REGION": "us-east-1", "AWS_REGION": "us-east-1",
           "REVIEWED_WORKFLOW": "gitlab-runners-apply.yml", "GITHUB_REPOSITORY": "aws-e/adp",
           "GITHUB_REPOSITORY_ID": "123", "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": definition,
           "GITHUB_EVENT_NAME": "workflow_dispatch",
           "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/gitlab-runners-apply.yml@refs/heads/main",
           "REQUESTED_ACCOUNT": "123456789012", "REQUESTED_ENVIRONMENT": "dev",
           "PROTECTED_ROLE_ARN": "arn:aws:iam::123456789012:role/adp-dev-gitlab-trusted-deployment",
           "GITLAB_APPROVED_RC_JSON": json.dumps(binding), "RUNNER_TEMP": str(tmp_path)}
    return {"git": git, "env": env, "binding": binding, "source": source,
            "definition": definition, "marker": marker, "directory": tmp_path}


def verify(candidate):
    return guard.verify(candidate["env"], now=datetime(2030, 1, 1, tzinfo=timezone.utc))


def test_reviewed_annotated_rc_tag_passes(candidate):
    assert verify(candidate) == "protected_rc"


def test_main_history_needs_no_rc_allowance(candidate):
    candidate["git"]("checkout", "main")
    candidate["env"]["ACCEPTED_REVISION"] = candidate["definition"]
    candidate["env"]["GITLAB_APPROVED_RC_JSON"] = ""
    assert verify(candidate) == "main_history"


@pytest.mark.parametrize("value", ["", "{}", "null", "[]", "malformed", "x" * 8193])
def test_unmerged_source_requires_exact_protected_allowance(candidate, value):
    candidate["env"]["GITLAB_APPROVED_RC_JSON"] = value
    with pytest.raises((ValueError, TypeError)):
        verify(candidate)


@pytest.mark.parametrize("key,value", [
    ("schema_version", True), ("repository", "other/repo"), ("repository_id", 456),
    ("source_revision", "c" * 40), ("definition_revision", "c" * 40),
    ("account_id", "999999999999"), ("region", "us-west-2"), ("environment", "prod"),
    ("expires_at", "2030-01-01T00:00:00Z"), ("expires_at", "invalid"),
    ("release_tag", "main"), ("release_tag", "v2030.01.01-rc.2"),
    ("workflow_contracts", {}), ("workflow_contracts", {"gitlab-runners-apply.yml": "c" * 64}),
    ("workflow_contracts", {"gitlab-runners-destroy.yml": "b" * 64}),
])
def test_rc_allowance_refuses_wrong_scope(candidate, key, value):
    candidate["binding"][key] = value
    candidate["env"]["GITLAB_APPROVED_RC_JSON"] = json.dumps(candidate["binding"])
    with pytest.raises(ValueError):
        verify(candidate)


@pytest.mark.parametrize("key,value", [
    ("ACCEPTED_REVISION", "c" * 40), ("ACCEPTED_DEFINITION", "c" * 40),
    ("WORKFLOW_REVISION", "c" * 40), ("ACCEPTED_DIGEST", "c" * 64), ("PROTECTED_DIGEST", ""),
    ("REQUESTED_REGION", "us-west-2"), ("PROTECTED_REGION", ""),
    ("GITHUB_REF", "refs/heads/candidate"), ("GITHUB_EVENT_NAME", "pull_request"),
    ("GITHUB_SHA", "c" * 40), ("GITHUB_REPOSITORY_ID", "456"),
    ("GITHUB_WORKFLOW_REF", "aws-e/adp/.github/workflows/gitlab-runners-apply.yml@refs/heads/candidate"),
    ("REQUESTED_ACCOUNT", ""), ("PROTECTED_ROLE_ARN", "arn:aws:iam::123456789012:role/another"),
])
def test_dispatch_or_protected_binding_drift_refused(candidate, key, value):
    candidate["env"][key] = value
    with pytest.raises(ValueError):
        verify(candidate)


def test_moved_origin_tag_refused_even_when_local_tag_is_unchanged(candidate):
    candidate["git"]("push", "--force", "origin", candidate["definition"] + ":refs/tags/" + candidate["binding"]["release_tag"])
    with pytest.raises(ValueError):
        verify(candidate)


@pytest.mark.parametrize("name", sorted(guard.WORKFLOWS))
@pytest.mark.parametrize("approved", [False, True])
def test_actual_workflow_runs_trusted_definition_guard_before_auth(candidate, name, approved):
    document = yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
    steps = next(iter(document["jobs"].values()))["steps"]
    source = next(step for step in steps if step.get("id") == "source")
    auth = next(step for step in steps if step.get("uses") == "./.github/actions/trusted-deployment")
    assert steps.index(source) < steps.index(auth)
    assert "if" not in source and "continue-on-error" not in source
    env = {**candidate["env"], "REVIEWED_WORKFLOW": name,
           "GITHUB_WORKFLOW_REF": f"aws-e/adp/.github/workflows/{name}@refs/heads/main"}
    if not approved:
        env["GITLAB_APPROVED_RC_JSON"] = ""
    result = subprocess.run(["bash", "-c", source["run"]], env=env, text=True, capture_output=True, timeout=10)
    assert (result.returncode == 0) is approved, result.stderr + result.stdout
    assert not candidate["marker"].exists()
    assert not list(candidate["directory"].glob("gitlab-source-guard.*"))
