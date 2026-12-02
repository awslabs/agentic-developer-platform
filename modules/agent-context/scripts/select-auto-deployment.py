"""Select full deployment using the reviewed policy and completed build inventory."""

import json
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen


BUILD_JOBS = {
    "Build ingestion", "Build codegraph-context", "Build litellm-proxy",
    "Build deepwiki", "Build context-mcp",
}

POLICY_PATH = Path(__file__).resolve().parents[1] / "deployment-policy.json"


def load_policy(path=POLICY_PATH):
    policy = json.loads(path.read_text())
    if (
        policy.get("schema_version") != 1
        or policy.get("automatic_full_deployment") not in {"enabled", "held"}
        or not isinstance(policy.get("reason"), str)
        or not policy["reason"].strip()
        or not isinstance(policy.get("tracking_issue"), str)
        or not re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/[1-9][0-9]*", policy["tracking_issue"])
    ):
        raise ValueError("Invalid Context deployment policy")
    return policy


def automatic_build_run(event, repository):
    run = event["workflow_run"]
    if (
        run["head_branch"] != "main"
        or run["head_repository"]["full_name"] != repository
        or run["path"] != ".github/workflows/agent-context-images-build.yml"
        or run["conclusion"] != "success"
    ):
        raise ValueError("Not a successful main image build")
    return run


def manual_full_deployment(inputs, policy):
    # Scoped promotions have their own digest/expected-current-image guards.
    scoped = [key for key in ("ingestion_only", "deepwiki_only") if inputs.get(key) in (True, "true")]
    if scoped:
        if len(scoped) != 1 or any(inputs.get(key) for key in (
            "manual_source_revision", "adp_source_revision", "adp_correlation", "adp_definition_revision",
            "release_receipt_sha256",
        )):
            raise ValueError("Choose one scoped promotion or a full deployment")
        return False
    if inputs.get("manual_source_revision") and inputs.get("adp_source_revision"):
        raise ValueError("Choose one reviewed source revision for a full deployment")
    if policy["automatic_full_deployment"] == "held":
        source = inputs.get("manual_source_revision") or inputs.get("adp_source_revision") or ""
        if not re.fullmatch(r"[0-9a-f]{40}", source):
            raise ValueError("Context release is held: full deployment needs a reviewed immutable source revision")
        if not re.fullmatch(r"[0-9a-f]{64}", inputs.get("release_receipt_sha256") or ""):
            raise ValueError("Context release is held: full deployment needs an approved release receipt digest")
    return True


def requires_full_deployment(payload):
    jobs = payload["jobs"]
    if payload["total_count"] != len(jobs):
        raise ValueError("Incomplete build job inventory")
    builds = set()
    for job in jobs:
        name = job["name"]
        if name == "Detect Changed Images":
            continue
        if name not in BUILD_JOBS:
            raise ValueError("Unknown build job; select deployment explicitly")
        if job["status"] != "completed" or job["conclusion"] != "success":
            raise ValueError("Build job did not succeed")
        builds.add(name)
    return bool(builds) and builds not in ({"Build ingestion"}, {"Build deepwiki"})


def main():
    # Checkout supplies policy from the trusted workflow revision. The file ships
    # with the hold-installing merge, so its first build is covered as well as
    # subsequent builds containing the same still-unreleased changes.
    policy = load_policy()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        full = manual_full_deployment(event.get("inputs", {}), policy)
    else:
        run = automatic_build_run(event, os.environ["GITHUB_REPOSITORY"])
        if policy["automatic_full_deployment"] == "held":
            write_selection(False)
            print("Automatic Context deployment held: " + policy["reason"])
            print("Release tracking: " + policy["tracking_issue"])
            return
        run_id, attempt = int(run["id"]), int(run["run_attempt"])
        if min(run_id, attempt) < 1:
            raise ValueError("Invalid build run identity")
        url = (
            f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
        )
        request = Request(url, headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
        })
        with urlopen(request, timeout=20) as response:
            full = requires_full_deployment(json.load(response))
    write_selection(full)
    if not full:
        print("Use ingestion_only or deepwiki_only with exact digests for scoped image promotion.")


def write_selection(full):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"full_deployment={str(full).lower()}\n")


if __name__ == "__main__":
    main()
