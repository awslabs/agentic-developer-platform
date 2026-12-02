"""Read Product-bound GitLab repositories through the installed ADP session transport."""

import argparse
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from time import sleep
from urllib.parse import quote, urlencode


def ready_repositories(api, product: str, project: str) -> list[dict]:
    path = "/orchestration/intake/gitlab-repositories?" + urlencode({"product_id": product, "project_id": project})
    for attempt in range(3):
        rows = api.request("GET", path)
        if rows:
            return rows
        # An empty freshness-filtered list does not prove that setup is missing.
        automation = api.request("GET", f"/v1/products/{quote(product, safe='')}/gitlab/automation")
        configured = (automation.get("available") and automation.get("enabled")
                      and any(repo.get("adp_project_id") == project for repo in automation.get("repositories", [])))
        if not configured:
            return []
        if automation.get("status") == "error":
            raise ValueError("GitLab Product automation needs attention; existing repository setup has not been removed")
        if attempt < 2:
            sleep(15)
    raise ValueError("GitLab repositories are configured but their live registration is temporarily not ready; retry after Product synchronization")


def discover(product: str, project: str) -> list[dict]:
    executable = shutil.which("adp")
    cli = Path(executable).resolve().parent if executable else None
    if cli is None or not (cli / "adp_common.py").is_file():
        raise ValueError("ADP CLI transport not found; install or update the ADP CLI")
    spec = importlib.util.spec_from_file_location("adp_flow_common", cli / "adp_common.py")
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    try:
        return ready_repositories(common.Api(), product, project)
    except common.CliError as error:
        raise ValueError(f"ADP GitLab repository discovery failed ({error.code}); check adp status and Product access") from None


def verify(facts: dict, selected: dict) -> None:
    registered = discover(facts["product_id"], facts["project_id"])
    for repo, binding in selected.items():
        matches = [item for item in registered if item["repository"] == repo
                   and item["project_id"] == facts["project_id"]
                   and item["repository_connection"] == binding["repository_connection"]]
        if len(matches) != 1:
            raise ValueError(f"{repo} is not a unique registered GitLab source for this Product and Project")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", required=True)
    parser.add_argument("--project", required=True, help="ADP Project ID, not the GitLab numeric project ID")
    args = parser.parse_args()
    try:
        print(json.dumps(discover(args.product, args.project), indent=2))
    except (ValueError, OSError) as error:
        print(f"GitLab repositories: {error}", file=sys.stderr)
        sys.exit(1)
