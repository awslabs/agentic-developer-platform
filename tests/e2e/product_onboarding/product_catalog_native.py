"""Independently read catalog work using this workflow's repository-scoped token."""

import json
import re

import requests


class NativeWorkReader:
    def __init__(self, environment, binding, works, *, http=requests):
        repository = environment.get("GITHUB_REPOSITORY_ID", "")
        token = environment.get("GH_TOKEN", "")
        if not re.fullmatch(r"[1-9][0-9]{0,19}", repository) or not token:
            raise ValueError("Catalog native read requires this workflow's repository identity and token")
        if not isinstance(works, list) or len(works) != 2:
            raise ValueError("Catalog history requires two selected native work references")
        if len({work.get("project_id") for work in works}) != 2 or len({work.get("node_id") for work in works}) != 2:
            raise ValueError("Catalog native work must cover distinct Product projects and provider records")
        for work in works:
            if (work.get("repository_id") != repository or type(work.get("number")) is not int or work["number"] <= 0
                    or not all(isinstance(work.get(key), str) and work[key] for key in ("project_id", "node_id", "updated_at"))):
                raise ValueError("Catalog native reference differs from this workflow repository")
        self.repository, self.token, self.binding, self.works, self.http = repository, token, binding, works, http

    def __repr__(self):
        return "<protected catalog native reader>"

    def __call__(self, product, session):
        if (session.get("actor_id") != self.binding["actor_id"] or session.get("tenant_id") != self.binding["tenant_id"]):
            raise ValueError("Catalog native read requires the verified fixture owner's session")
        matches = [work for work in self.works if work["project_id"] == product["project_id"] and work["node_id"] == product["work_id"]]
        if len(matches) != 1:
            raise ValueError("Catalog native read differs from the pinned Product work reference")
        work = matches[0]
        record = read_native_issue({"GITHUB_REPOSITORY_ID": self.repository, "GH_TOKEN": self.token}, work["number"], http=self.http)
        if (not isinstance(record, dict) or record.get("node_id") != work["node_id"]
                or record.get("number") != work["number"] or record.get("updated_at") != work["updated_at"]
                or "pull_request" in record):
            raise ValueError("Native catalog work identity or revision changed")
        return [{"id": record["node_id"], "project_id": work["project_id"], "revision": record["updated_at"]}]


def read_native_issue(environment, number, *, http=requests):
    repository, token = environment.get("GITHUB_REPOSITORY_ID", ""), environment.get("GH_TOKEN", "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", repository) or not token or type(number) is not int or number < 1:
        raise ValueError("Catalog native read requires this workflow repository and an issue number")
    with http.get(
        f"https://api.github.com/repositories/{repository}/issues/{number}",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        timeout=30, allow_redirects=False, stream=True,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Native catalog work read refused: HTTP {response.status_code}")
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=8192):
            size += len(chunk)
            if size > 65536:
                raise ValueError("Native catalog work response exceeds its bound")
            chunks.append(chunk)
    record = json.loads(b"".join(chunks))
    if (not isinstance(record, dict) or record.get("number") != number or "pull_request" in record
            or any(not isinstance(record.get(key), str) or not record[key] for key in ("node_id", "updated_at"))):
        raise ValueError("Native catalog work identity or revision changed")
    return record
