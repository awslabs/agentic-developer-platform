#!/usr/bin/env python3
"""Verify real GitLab Rails/API readiness locally without disclosing credentials."""

import argparse
import json
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import boto3


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def verify(environment, region, version):
    actual = subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", "gitlab-ce"], text=True).strip()
    if actual != version:
        raise ValueError("Installed GitLab package differs from the release selection")
    config = json.loads(Path("/opt/gitlab/embedded/service/gitlab-rails/config/adp-sso.json").read_text())
    if config.get("relative_root") != "/gitlab" or not config.get("cli_application_id"):
        raise ValueError("Browser/CLI sign-in configuration is incomplete")
    for name in ("adp_jwt_validation.rb", "adp_cli_oauth.rb"):
        if Path("/opt/adp-gitlab", name).read_bytes() != Path("/opt/gitlab/embedded/service/gitlab-rails/config/initializers", name).read_bytes():
            raise ValueError("Installed sign-in handlers differ from the selected release")
    token = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=f"adp/{environment}/gitlab-admin-token")["SecretString"]
    public_url = boto3.client("ssm", region_name=region).get_parameter(Name=f"/adp/{environment}/gitlab/url")["Parameter"]["Value"]
    headers = {"PRIVATE-TOKEN": token, "Host": urlsplit(public_url).netloc}
    base = "http://127.0.0.1/gitlab/api/v4/"
    opener = urllib.request.build_opener(NoRedirect)
    deadline = time.monotonic() + 300
    while True:
        try:
            user_request = urllib.request.Request(base + "user", headers=headers)
            with opener.open(user_request, timeout=10) as response:
                user = json.load(response)
            if user.get("username") != "adp-home-reconciler" or not user.get("is_admin"):
                raise ValueError("Stored reconciler credential has unexpected authority")
            with opener.open(urllib.request.Request(base + "version", headers=headers), timeout=10) as response:
                served = json.load(response)
            if served.get("version") != version.split("-ce.")[0]:
                raise ValueError("GitLab API is serving a different version")
            with opener.open(urllib.request.Request(base + "personal_access_tokens/self", headers=headers), timeout=10) as response:
                credential = json.load(response)
            if not credential.get("active") or credential.get("revoked"):
                raise ValueError("Stored reconciler credential is inactive")
            print(json.dumps({"status": "passed", "version": served["version"], "credential_active": True, "sso_and_cli_handlers_match": True}))
            return
        except (urllib.error.URLError, TimeoutError):
            if time.monotonic() >= deadline:
                raise RuntimeError("GitLab authenticated API did not become ready") from None
            time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    verify(args.environment, args.region, args.version)
