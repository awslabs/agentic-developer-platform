#!/usr/bin/env python3
"""Gate GitLab source before authentication, from the maintained definition only."""

from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

WORKFLOWS = {"gitlab-infra-apply.yml", "gitlab-runners-apply.yml", "gitlab-runners-qualify.yml"}
RC_FIELDS = {"schema_version", "repository", "repository_id", "environment", "account_id", "region",
             "source_revision", "definition_revision", "release_tag", "expires_at", "workflow_contracts"}
TARGET_FIELDS = {"deployment_scope", "github_environment"}


def require(condition):
    if not condition:
        raise ValueError("reviewed GitLab source binding not verified")


def deployment_target(account, environment, region, scope="legacy"):
    """Two deterministic names; callers cannot supply an arbitrary environment."""
    require(isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)
            and isinstance(environment, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", environment)
            and isinstance(region, str) and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region)
            and scope in {"legacy", "account"})
    name = f"adp-gitlab-deploy-{environment}" + (f"-{account}" if scope == "account" else "")
    return {"environment": name, "deployment_scope": scope, "account_id": account, "region": region,
            "role_arn": f"arn:aws:iam::{account}:role/adp-{environment}-gitlab-trusted-deployment"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def github_read(path, token):
    # These two APIs support Actions(read), available to GITHUB_TOKEN. Do not
    # read environment variables: that API needs Environments(read), which
    # workflow permissions cannot grant to GITHUB_TOKEN.
    require(path.startswith("/repos/") and isinstance(token, str) and token)
    request = urllib.request.Request("https://api.github.com" + path, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
        require(response.status == 200)
        body = response.read(1048577)
        require(len(body) <= 1048576)
        return json.loads(body)


def preflight_target(env, *, read=github_read):
    """Run without a job environment, before GitHub can create one implicitly."""
    repository = env["GITHUB_REPOSITORY"]
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            and env["GITHUB_REF"] == "refs/heads/main"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and env["GITHUB_SHA"] == env["WORKFLOW_REVISION"]
            and re.fullmatch(r"[0-9a-f]{40}", env["WORKFLOW_REVISION"]))
    target = deployment_target(env["REQUESTED_ACCOUNT"], env["REQUESTED_ENVIRONMENT"],
                               env["REQUESTED_REGION"], env.get("DEPLOYMENT_SCOPE", "legacy"))
    require(not env.get("REQUESTED_CUSTOMER_ACCOUNT")
            or env["REQUESTED_CUSTOMER_ACCOUNT"] == target["account_id"])
    path = f"/repos/{repository}/environments/" + urllib.parse.quote(target["environment"], safe="")
    actual = read(path, env["GH_TOKEN"])
    require(isinstance(actual, dict) and actual.get("name") == target["environment"]
            and type(actual.get("id")) is int and actual["id"] > 0
            and actual.get("deployment_branch_policy") == {
                "protected_branches": False, "custom_branch_policies": True})
    # Request two rows: more than one is already outside the exact main-only
    # contract. The total count prevents a paginated or truncated result passing.
    branches = read(path + "/deployment-branch-policies?per_page=2&page=1", env["GH_TOKEN"])
    policies = branches.get("branch_policies") if isinstance(branches, dict) else None
    require(isinstance(branches, dict) and type(branches.get("total_count")) is int
            and branches["total_count"] == 1 and isinstance(policies, list) and len(policies) == 1
            and policies[0].get("name") == "main" and policies[0].get("type", "branch") == "branch")
    return {**target, "environment_id": str(actual["id"]),
            "upper_scope_rc_present": "true" if env.get("UPPER_SCOPE_APPROVED_RC_JSON", "") else "false"}


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False, timeout=30)
    require(result.returncode in {0, 1} if args[0] == "merge-base" else result.returncode == 0)
    return result.returncode, result.stdout.strip()


def verify(env, *, call=git, now=None):
    source, definition = env["ACCEPTED_REVISION"], env["WORKFLOW_REVISION"]
    digest, workflow = env["ACCEPTED_DIGEST"], env["REVIEWED_WORKFLOW"]
    repository = env["GITHUB_REPOSITORY"]
    target = deployment_target(env["REQUESTED_ACCOUNT"], env["REQUESTED_ENVIRONMENT"],
                               env["REQUESTED_REGION"], env.get("DEPLOYMENT_SCOPE", "legacy"))
    require(env["SELECTED_GITHUB_ENVIRONMENT"] == target["environment"]
            and env["SELECTED_ROLE_ARN"] == env["PROTECTED_ROLE_ARN"] == target["role_arn"]
            and env["SELECTED_REGION"] == env["PROTECTED_REGION"] == target["region"]
            and env["UPPER_SCOPE_RC_PRESENT"] in {"true", "false"})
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

    # The no-environment job can see only repository/organization vars. An RC
    # exception must not fall back to that scope when its protected environment
    # has no allowance. This observes the two job contexts; it does not freeze
    # settings against an external administrator changing them during a run.
    require(env["UPPER_SCOPE_RC_PRESENT"] == "false")
    raw = env.get("GITLAB_APPROVED_RC_JSON", "")
    require(isinstance(raw, str) and 0 < len(raw) <= 8192)
    binding = json.loads(raw)
    require(isinstance(binding, dict) and set(binding) in (RC_FIELDS, RC_FIELDS | TARGET_FIELDS)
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
    require((target["deployment_scope"] == "legacy" and not TARGET_FIELDS & set(binding))
            or (binding.get("deployment_scope") == target["deployment_scope"]
                and binding.get("github_environment") == target["environment"]))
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
        if sys.argv[1:] == ["--target-preflight"]:
            target = preflight_target(os.environ)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                for key, value in target.items():
                    output.write(f"{key}={value}\n")
            print("Existing main-only GitLab deployment environment verified")
            return 0
        require(not sys.argv[1:])
        mode = verify(os.environ)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        print("::error::Reviewed GitLab source binding not verified; authenticate only after main history or the exact protected RC passes.")
        return 1
    print("Reviewed GitLab source verified: " + mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
