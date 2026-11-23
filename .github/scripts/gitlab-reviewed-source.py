#!/usr/bin/env python3
"""Gate GitLab source before authentication, from the maintained definition only."""

from datetime import datetime, timezone
import json
import os
import re
import subprocess

WORKFLOWS = {"gitlab-infra-apply.yml", "gitlab-runners-apply.yml", "gitlab-runners-qualify.yml"}
RC_FIELDS = {"schema_version", "repository", "repository_id", "environment", "account_id", "region",
             "source_revision", "definition_revision", "release_tag", "expires_at", "workflow_contracts"}


def require(condition):
    if not condition:
        raise ValueError("reviewed GitLab source binding not verified")


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False, timeout=30)
    require(result.returncode in {0, 1} if args[0] == "merge-base" else result.returncode == 0)
    return result.returncode, result.stdout.strip()


def verify(env, *, call=git, now=None):
    source, definition = env["ACCEPTED_REVISION"], env["WORKFLOW_REVISION"]
    digest, workflow = env["ACCEPTED_DIGEST"], env["REVIEWED_WORKFLOW"]
    repository = env["GITHUB_REPOSITORY"]
    require(re.fullmatch(r"[0-9a-f]{40}", source) and re.fullmatch(r"[0-9a-f]{40}", definition)
            and env["ACCEPTED_DEFINITION"] == definition
            and re.fullmatch(r"[0-9a-f]{64}", digest) and digest == env["PROTECTED_DIGEST"]
            and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", env["REQUESTED_REGION"])
            and env["REQUESTED_REGION"] == env["PROTECTED_REGION"]
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            and workflow in WORKFLOWS and env["GITHUB_REF"] == "refs/heads/main"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_SHA"] == definition
            and env["GITHUB_WORKFLOW_REF"] == f"{repository}/.github/workflows/{workflow}@refs/heads/main")
    require(call("rev-parse", "HEAD")[1] == source)
    require(call("merge-base", "--is-ancestor", definition, "refs/remotes/origin/main")[0] == 0)
    if call("merge-base", "--is-ancestor", source, "refs/remotes/origin/main")[0] == 0:
        return "main_history"

    raw = env.get("GITLAB_APPROVED_RC_JSON", "")
    require(isinstance(raw, str) and 0 < len(raw) <= 8192)
    binding = json.loads(raw)
    require(isinstance(binding, dict) and set(binding) == RC_FIELDS
            and type(binding["schema_version"]) is int and binding["schema_version"] == 1
            and type(binding["repository_id"]) is int and binding["repository_id"] > 0
            and str(binding["repository_id"]) == env["GITHUB_REPOSITORY_ID"]
            and binding["repository"] == repository and binding["source_revision"] == source
            and binding["definition_revision"] == definition
            and re.fullmatch(r"[0-9]{12}", env["REQUESTED_ACCOUNT"])
            and binding["account_id"] == env["REQUESTED_ACCOUNT"]
            and binding["region"] == env["REQUESTED_REGION"]
            and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", env["REQUESTED_ENVIRONMENT"])
            and binding["environment"] == env["REQUESTED_ENVIRONMENT"]
            and env["PROTECTED_ROLE_ARN"] ==
                f"arn:aws:iam::{binding['account_id']}:role/adp-{binding['environment']}-gitlab-trusted-deployment")
    contracts = binding["workflow_contracts"]
    require(isinstance(contracts, dict) and contracts and set(contracts) <= WORKFLOWS
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in contracts.values()) and contracts.get(workflow) == digest)
    require(isinstance(binding["expires_at"], str)
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", binding["expires_at"]))
    expires = datetime.fromisoformat(binding["expires_at"].replace("Z", "+00:00"))
    require(expires > (now or datetime.now(timezone.utc)))
    tag = binding["release_tag"]
    require(isinstance(tag, str) and re.fullmatch(r"v[0-9]{4}[.][0-9]{2}[.][0-9]{2}-rc[.][1-9][0-9]*", tag))
    # Re-read the exact origin tag; a stale local tag or a caller-provided SHA
    # alone cannot stand in for the reviewed release publication.
    ref = "refs/tags/" + tag
    rows = call("ls-remote", "--exit-code", "origin", ref, ref + "^{}")[1].splitlines()
    remote = {}
    for row in rows:
        value, name = row.split()
        require(name in {ref, ref + "^{}"} and name not in remote and re.fullmatch(r"[0-9a-f]{40}", value))
        remote[name] = value
    require(ref in remote and remote.get(ref + "^{}", remote[ref]) == source)
    return "protected_rc"


def main():
    try:
        mode = verify(os.environ)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        print("::error::Reviewed GitLab source binding not verified; authenticate only after main history or the exact protected RC passes.")
        return 1
    print("Reviewed GitLab source verified: " + mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
