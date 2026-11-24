"""Project-scoped credentials and checkout for protected GitLab workers."""
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def credential(fields, env):
    """Git may request other remotes; never send this credential to them."""
    url = urlsplit(env.get("ADP_GITLAB_INSTANCE", ""))
    repository = env.get("TARGET_REPO", "")
    expected = (url.path.strip("/") + "/" + repository).lstrip("/")
    if (fields.get("protocol") != "https" or fields.get("host") != url.netloc
            or fields.get("path", "").removesuffix(".git") != expected):
        return None
    return Path(env["ADP_GITLAB_TOKEN_FILE"]).read_text().strip()


def prepare(session, envelope, workspace, directory):
    instance, repo = session["instance"], session["repository"]
    url = urlsplit(instance)
    if (url.scheme != "https" or url.username or url.password or url.query or url.fragment
            or session["product_id"] != envelope.get("product_id")
            or session["adp_project_id"] != envelope.get("project_id")
            or session.get("persona", "agent-codex-developer") != envelope.get("persona")
            or repo != envelope["source_ref"]["repo"] or session["issue"] != envelope["source_ref"]["issue"]
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", repo)
            or any(p in {".", ".."} for p in repo.split("/"))):
        raise RuntimeError("GitLab session does not match protected dispatch")
    token_file = Path(directory) / "gitlab-token"
    token_file.write_text(session["token"])
    token_file.chmod(0o600)
    env = os.environ.copy()
    # Keep GitHub and instance credentials out of this repository's process.
    for key in list(env):
        if key in {"GH_TOKEN", "GH_APP_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "GITLAB_API_TOKEN"}:
            env.pop(key)
    env.update(ADP_REPOSITORY_PROVIDER="gitlab", ADP_GITLAB_INSTANCE=instance,
               ADP_GITLAB_PROJECT_ID=str(session["project_id"]), ADP_GITLAB_TOKEN_FILE=str(token_file),
               ADP_GITLAB_DEFAULT_BRANCH=session["default_branch"], ADP_GITLAB_TARGET_KIND=session.get("target_kind", "issue"), TARGET_REPO=repo,
               ISSUE_NUMBER=str(session["issue"]), AGENT_TYPE=envelope["persona"],
               ADP_TOKEN_MODE="gitlab_project", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false")
    helper = f"!python3 {Path(__file__).resolve()}"
    env.update(GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="",
               GIT_CONFIG_KEY_1="credential.helper", GIT_CONFIG_VALUE_1=helper,
               GIT_CONFIG_KEY_2="credential.useHttpPath", GIT_CONFIG_VALUE_2="true")
    def git(*args):
        result = subprocess.run(["git", *args], env=env, cwd=workspace, capture_output=True, text=True, timeout=180)
        if result.returncode:
            # Neither provider stderr nor clone URLs can disclose credentials.
            raise RuntimeError(f"GitLab checkout operation {args[0]} failed (exit {result.returncode})")
        return result.stdout.strip()
    Path(workspace).mkdir(parents=True, exist_ok=True)
    git("clone", "--", f"{instance}/{repo}.git", ".")
    review = session.get("review") or session.get("implementation")
    if review:
        if session.get("review"):
            matched = envelope["persona"] == "agent-codex-reviewer" and review["number"] == envelope["source_ref"].get("pr")
        else:
            retained = envelope.get("bound_pull_request") or {}
            matched = (envelope["persona"] == "agent-codex-developer" and envelope.get("channel") == "orchestration"
                       and review["number"] == retained.get("pr_number") and review["expected_head_sha"] == retained.get("head_sha")
                       and retained.get("provider") == "gitlab" and retained.get("provider_instance") == instance)
        if not matched:
            raise RuntimeError("GitLab implementation session mismatch")
        branch = review["head_ref"]
        git("check-ref-format", "--branch", branch)
        git("checkout", "-B", branch, f"origin/{branch}")
        if git("rev-parse", "HEAD") != review["expected_head_sha"]:
            raise RuntimeError("GitLab MR changed before reviewer checkout")
    else:
        # Engine run IDs contain ':'; hash the full identity into a stable Git
        # ref component rather than embedding transport syntax in a branch.
        suffix = hashlib.sha256(envelope["message_id"].encode()).hexdigest()[:12]
        branch = (f"agent/aidlc-issue-{session['issue']}" if envelope["persona"] == "aidlc"
                  else f"agent/codex-issue-{session['issue']}-{suffix}")
        operations = session.get("operations")
        base = f"origin/{session['default_branch']}"
        if operations:
            if envelope["persona"] != "agent-codex-operations" or operations["issue"] != session["issue"]:
                raise RuntimeError("GitLab operations session mismatch")
            git("check-ref-format", "--branch", operations["ref"])
            base = f"origin/{operations['ref']}"
            if git("rev-parse", base) != operations["base_sha"]:
                raise RuntimeError("Approved GitLab recovery source changed")
        if envelope["persona"] == "aidlc" and git("branch", "-r", "--list", f"origin/{branch}"):
            base = f"origin/{branch}"
        git("checkout", "-b", branch, base)
    git("config", "user.name", "ADP Developer")
    git("config", "user.email", "adp-developer@noreply.invalid")
    return env


if __name__ == "__main__" and sys.argv[1:] == ["get"]:
    fields = dict(line.rstrip("\n").split("=", 1) for line in sys.stdin if "=" in line)
    token = credential(fields, os.environ)
    if token:
        sys.stdout.write(f"username=oauth2\npassword={token}\n\n")
