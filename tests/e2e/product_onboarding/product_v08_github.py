"""Explicitly configured GitHub App authority for owned repository regression.

No App installation, permission or template is modified during setup. The
private key stays in memory and is never part of a fixture journal or evidence.
"""

from datetime import datetime, timezone
import json
import os
import re
import time

import jwt
import requests


class GitHubAppTransport:
    def __init__(self, app_id, private_key, installation_id, *, send=None):
        if not str(app_id).isdigit() or not str(installation_id).isdigit() or not isinstance(private_key, str) or not private_key:
            raise ValueError("Repository fixture needs configured GitHub App authority")
        self.app_id, self.private_key, self.installation_id = str(app_id), private_key, str(installation_id)
        self.send = send or requests.request
        self.token, self.expires_at = None, 0

    def __repr__(self):
        return "<protected GitHub repository fixture transport>"

    def app_token(self):
        now = int(time.time())
        return jwt.encode({"iat": now - 30, "exp": now + 300, "iss": self.app_id}, self.private_key, algorithm="RS256")

    def request(self, method, path, token):
        response = self.send(method, "https://api.github.com" + path, headers={
            "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        }, timeout=30, allow_redirects=False)
        if response.status_code == 204:
            return 204, None
        # Do not return provider error bodies: they are not evidence and may
        # contain diagnostics outside the owned fixture's scope.
        if response.status_code not in (200, 201):
            return response.status_code, None
        return response.status_code, response.json()

    def __call__(self, method, path):
        if method == "GET" and path == "/app/installations/" + self.installation_id:
            return self.request(method, path, self.app_token())
        if method not in ("GET", "DELETE") or not path.startswith(("/repositories/", "/repos/")) or any(value in path for value in ("?", "#", "..")):
            raise ValueError("Repository fixture transport only supports bounded reads and owned deletion")
        if self.token is None or time.time() >= self.expires_at - 60:
            status, value = self.request("POST", "/app/installations/" + self.installation_id + "/access_tokens", self.app_token())
            if status != 201 or not isinstance(value, dict) or not isinstance(value.get("token"), str) or not value["token"]:
                raise RuntimeError("Repository installation token could not be issued")
            expiry = datetime.fromisoformat(value.get("expires_at", "").replace("Z", "+00:00"))
            if expiry.tzinfo is None or expiry.timestamp() <= datetime.now(timezone.utc).timestamp() + 60:
                raise ValueError("Repository installation token has no usable provider expiry")
            self.token, self.expires_at = value["token"], expiry.timestamp()
        return self.request(method, path, self.token)


def configured_transport(*, environ=None):
    import boto3

    environ = os.environ if environ is None else environ
    combined = environ.get("PRODUCT_V08_GITHUB_APP_SECRET_ARN", "")
    split = [environ.get("PRODUCT_V08_GITHUB_APP_" + part + "_SECRET_ARN", "") for part in ("ID", "KEY")]
    if (combined and any(split)) or (not combined and not all(split)):
        raise ValueError("Repository acceptance needs either PRODUCT_V08_GITHUB_APP_SECRET_ARN or both "
                         "PRODUCT_V08_GITHUB_APP_ID_SECRET_ARN and PRODUCT_V08_GITHUB_APP_KEY_SECRET_ARN")
    references = [combined] if combined else split
    if any(not re.fullmatch(r"arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+", value) for value in references):
        raise ValueError("Repository acceptance configuration contains an invalid protected secret reference")
    names = ("PRODUCT_V08_INSTALLATION_ID", "PRODUCT_V08_CONNECTION_ID", "PRODUCT_V08_TEMPLATE_ID")
    values = {name: environ.get(name, "") for name in names}
    if not all(values.values()):
        raise ValueError("Repository acceptance needs " + ", ".join(name for name, value in values.items() if not value))
    if (any(not re.fullmatch(r"[1-9][0-9]{0,19}", values[name]) for name in names[::2])
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", values[names[1]])):
        raise ValueError("Repository acceptance configuration contains an invalid protected reference")

    def read(reference):
        value = boto3.client("secretsmanager", region_name=reference.split(":")[3]).get_secret_value(SecretId=reference)["SecretString"]
        if not isinstance(value, str) or not 0 < len(value) <= 65536:
            raise ValueError("Repository App secret has no bounded text value")
        return value

    if combined:
        secret = json.loads(read(combined))
        if not isinstance(secret, dict):
            raise ValueError("Combined repository App secret must be a JSON object")
        app_id, private_key = secret.get("app_id"), secret.get("private_key")
    else:
        app_id, private_key = (read(reference).strip() for reference in split)
    transport = GitHubAppTransport(app_id, private_key, values[names[0]])
    status, installation = transport("GET", "/app/installations/" + values[names[0]])
    if (status != 200 or not isinstance(installation, dict) or installation.get("repository_selection") != "all"
            or str(installation.get("id")) != values[names[0]]
            or installation.get("permissions", {}).get("administration") != "write"
            or installation.get("permissions", {}).get("contents") != "write"):
        raise ValueError("Repository acceptance needs an existing installation with all-repository access and administration/contents write")
    status, template = transport("GET", "/repositories/" + values[names[2]])
    if (status != 200 or not isinstance(template, dict) or str(template.get("id")) != values[names[2]]
            or template.get("is_template") is not True
            or template.get("owner", {}).get("id") != installation.get("account", {}).get("id")):
        raise ValueError("Repository acceptance needs an accessible existing template in the selected installation")
    return transport, installation, template, values[names[1]]
