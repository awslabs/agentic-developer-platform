#!/usr/bin/env python3
"""Run as root on GitLab after key provisioning. Installs the ADP login provider."""

import argparse
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import boto3

BEGIN = "# BEGIN ADP PORTAL SSO"
END = "# END ADP PORTAL SSO"


def configure(environment, region, portal_url, guard_file):
    parsed = urlsplit(portal_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("portal-url must be the HTTPS ADP origin")
    portal_url = portal_url.rstrip("/")
    ssm = boto3.client("ssm", region_name=region)
    public = ssm.get_parameter(Name=f"/adp/{environment}/gitlab/jwt-public-key")["Parameter"]["Value"]
    Path("/etc/gitlab/adp-jwt-public-key.pem").write_text(public)
    gitlab_url = ssm.get_parameter(Name=f"/adp/{environment}/gitlab/url")["Parameter"]["Value"]
    config = {
        "issuer": f"urn:adp:gateway:{environment}",
        "audience": f"adp-gitlab-{environment}",
        "relative_root": urlsplit(gitlab_url).path.rstrip("/"),
    }
    runtime_config = Path("/opt/gitlab/embedded/service/gitlab-rails/config/adp-sso.json")
    runtime_config.write_text(json.dumps(config))
    runtime_config.chmod(0o644)
    for file in ("adp-jwt-public-key.pem",):
        os.chmod("/etc/gitlab/" + file, 0o644)
    destination = Path("/opt/gitlab/embedded/service/gitlab-rails/config/initializers/adp_jwt_validation.rb")
    destination.write_bytes(Path(guard_file).read_bytes())
    os.chmod(destination, 0o644)
    path = Path("/etc/gitlab/gitlab.rb")
    source = path.read_text()
    if BEGIN in source:
        start = source.index(BEGIN)
        finish = source.index(END, start) + len(END)
        source = source[:start] + source[finish:]
    block = f"""{BEGIN}
gitlab_rails['omniauth_enabled'] = true
# Accounts and identities are provisioned by ADP before sign-in. No email linking.
gitlab_rails['omniauth_allow_single_sign_on'] = []
gitlab_rails['omniauth_auto_link_user'] = []
gitlab_rails['omniauth_block_auto_created_users'] = true
gitlab_rails['omniauth_auto_sign_in_with_provider'] = 'jwt'
# Exclude query strings containing login credentials from nginx access logs.
nginx['log_format'] = '$remote_addr - $remote_user [$time_local] "$request_method $uri $server_protocol" $status $body_bytes_sent'
gitlab_rails['omniauth_providers'] = Array(gitlab_rails['omniauth_providers']).reject {{ |p| p[:name] == 'jwt' }}
gitlab_rails['omniauth_providers'] << {{
  name: 'jwt', label: 'ADP', args: {{
    algorithm: 'RS256', secret: File.read('/etc/gitlab/adp-jwt-public-key.pem'),
    uid_claim: 'sub', required_claims: %w[iss aud sub iat exp jti email name return_path], valid_within: 65,
    info_map: {{ name: 'name', email: 'email', nickname: 'username' }},
    auth_url: {json.dumps(portal_url + "/gitlab-launch")}
  }}
}}
{END}
"""
    path.write_text(source.rstrip() + "\n\n" + block)
    os.chmod(path, 0o600)
    subprocess.run(["gitlab-ctl", "reconfigure"], check=True)
    subprocess.run(
        [
            "gitlab-rails",
            "runner",
            """
settings = ApplicationSetting.current
settings.update!(signup_enabled: false, default_project_visibility: 0, default_group_visibility: 0,
  restricted_visibility_levels: [10, 20], user_default_external: true)
""",
        ],
        check=True,
    )
    subprocess.run(["gitlab-ctl", "restart", "puma"], check=True)
    print("ADP portal sign-in configured. Verify login before enabling the frontend feature.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, choices=["dev", "test", "prod"])
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--portal-url", required=True)
    parser.add_argument("--guard-file", required=True)
    args = parser.parse_args()
    configure(args.environment, args.region, args.portal_url, args.guard_file)
