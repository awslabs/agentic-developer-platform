"""Small glab REST adapter. Uses the ADP-configured host, never an ambient CI token."""

import json
import os
import re
import subprocess
from urllib.parse import urlencode, urlsplit


class GitLabError(ValueError):
    def __init__(self, message: str, status: int | None):
        super().__init__(message)
        self.status = status


class GitLab:
    def __init__(self, instance: str):
        self.instance = instance
        self.host = urlsplit(instance).netloc
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith(("GITLAB_", "CI_", "GLAB_"))
                            and key not in {"OAUTH_TOKEN", "REMOTE_URL", "GIT_DIR", "GIT_WORK_TREE"}}
        # Keep the owner's explicit configuration location, but no credential/host overrides.
        if "GLAB_CONFIG_DIR" in os.environ:
            self.environment["GLAB_CONFIG_DIR"] = os.environ["GLAB_CONFIG_DIR"]
        self.environment["GLAB_CHECK_UPDATE"] = "false"
        for key, expected in (("api_host", self.host), ("api_protocol", "https"),
                              ("subfolder", urlsplit(instance).path.strip("/"))):
            actual = self.run("config", "get", key, "--host", self.host)
            if actual.strip("/") != expected:
                raise ValueError(f"glab {key} does not match registered instance; run adp gitlab setup")

    def run(self, *args: str, body=None) -> str:
        result = subprocess.run(["glab", *args], input=json.dumps(body) if body is not None else None,
                                capture_output=True, text=True, cwd="/", env=self.environment, timeout=120)
        if result.returncode:
            # CLI stderr can contain response bodies or credential diagnostics.
            statuses = re.findall(r"\bHTTP(?:/[\d.]+)?\s+(4\d\d|5\d\d)\b", result.stderr)
            status = f" (HTTP {statuses[-1]})" if statuses else ""
            raise GitLabError(f"glab {args[0]} failed{status}; check ADP GitLab authentication and project access",
                              int(statuses[-1]) if statuses else None)
        return result.stdout.strip()

    def api(self, endpoint: str, *, body=None):
        args = ["api", "--hostname", self.host, endpoint, "--method", "POST" if body is not None else "GET"]
        if body is not None:
            args += ["--input", "-"]
        return json.loads(self.run(*args, body=body))

    def pages(self, endpoint: str, **query) -> list:
        result = []
        for page in range(1, 101):
            batch = self.api(endpoint + "?" + urlencode({**query, "per_page": 100, "page": page}))
            if not isinstance(batch, list):
                raise ValueError("GitLab returned an invalid collection")
            result.extend(batch)
            if len(batch) < 100:
                return result
        raise ValueError("GitLab search exceeded 100 pages; narrow the backlog before publishing")

    def verify_project(self, repo: str, project_id: int) -> None:
        project = self.api(f"projects/{project_id}")
        if (project.get("id") != project_id or project.get("path_with_namespace") != repo
                or project.get("web_url") != f"{self.instance}/{repo}"):
            raise ValueError("GitLab project readback differs from registered repository binding")
        if project.get("archived") or project.get("issues_enabled") is False:
            raise ValueError("GitLab project is archived or issues are disabled")

    def issue_entry(self, issue: dict, item: dict, project_id: int, *, created: bool) -> dict:
        iid = issue.get("iid")
        if (type(iid) is not int or iid <= 0 or issue.get("project_id") != project_id
                or issue.get("title") != item["title"]
                or issue.get("web_url") not in {f"{self.instance}/{item['repository']}/-/{kind}/{iid}"
                                               for kind in ("issues", "work_items")}):
            raise ValueError("GitLab issue readback differs from requested repository/title")
        return {"repository": item["repository"], "title": item["title"], "number": iid,
                "node_id": issue["id"], "url": issue["web_url"], "linked": False,
                "created_at": issue.get("created_at") if created else None,
                "repository_connection": {"provider": "gitlab", "instance": self.instance, "project_id": project_id}}

    def link(self, parent: dict, child: dict) -> bool:
        project = parent["repository_connection"]["project_id"]
        target = child["repository_connection"]["project_id"]
        endpoint = f"projects/{project}/issues/{parent['number']}/links"

        def exists():
            return any(issue.get("project_id") == target and issue.get("iid") == child["number"]
                       for issue in self.pages(endpoint))

        if exists():
            return True
        self.api(endpoint, body={"target_project_id": target, "target_issue_iid": child["number"], "link_type": "relates_to"})
        return exists()
