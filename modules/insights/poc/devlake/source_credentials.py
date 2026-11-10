"""Selected GitHub OIDC roles for protected POC workflows."""

import json
import os
import re
import subprocess
import sys


WORKFLOWS = {
    "DevLake POC",
    "DevLake POC / independent infrastructure measurement",
    "DevLake POC / independent collection source",
    "DevLake POC / offline qualification",
    "DevLake POC / bounded window",
    "DevLake POC / sealed operating source",
    "Insights POC artifact finalizer",
}


REMOVED = {"AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
           "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_SECURITY_TOKEN",
           "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
           "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
           "AWS_SDK_LOAD_CONFIG"}


def _selected_environment(environment):
    base = {key: value for key, value in environment.items() if key not in REMOVED}
    base["AWS_EC2_METADATA_DISABLED"] = "true"
    return base


def _identity(environment, execute):
    return json.loads(execute(["aws", "sts", "get-caller-identity", "--output", "json"],
                              env=environment, stderr=subprocess.DEVNULL, text=True, timeout=30))


def selection(environment):
    account = environment.get("ADP_DEVLAKE_ACCOUNT", "")
    base = environment.get("ADP_DEVLAKE_SOURCE_BASE_ROLE", "")
    try:
        roles = json.loads(environment.get("ADP_DEVLAKE_SOURCE_ROLES", ""))
    except (ValueError, TypeError):
        roles = None
    if (environment.get("GITHUB_ACTIONS") != "true" or
            environment.get("GITHUB_WORKFLOW") not in WORKFLOWS or
            environment.get("GITHUB_REPOSITORY") != "aws-e/adp" or
            environment.get("GITHUB_REF") != "refs/heads/main" or
            environment.get("GITHUB_EVENT_NAME") not in {"workflow_dispatch", "workflow_call", "schedule"} or
            not re.fullmatch(r"[0-9]{12}", account) or
            not re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+", base) or
            not isinstance(roles, dict) or not roles or
            any(not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", label) or
                not isinstance(role, str) or
                not re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+", role)
                for label, role in roles.items()) or
            not all(environment.get(key) for key in
                    ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"))):
        raise ValueError("selected source OIDC roles or session are unavailable")
    return account, base, roles


def _matches(identity, account, role):
    return (identity.get("Account") == account and isinstance(identity.get("Arn"), str) and
            identity["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[-1]}/"))


def broker(label, *command, environment=None, execute=subprocess.check_output):
    environment = dict(os.environ if environment is None else environment)
    account, base, roles = selection(environment)
    if label not in roles or not command or command[0] != "aws":
        raise ValueError("source connection label or command is not selected")
    base_environment = _selected_environment(environment)
    try:
        if not _matches(_identity(base_environment, execute), account, base):
            raise ValueError("source OIDC base identity differs")
        role = roles[label]
        session = dict(base_environment)
        if role != base:
            response = json.loads(execute(["aws", "sts", "assume-role", "--role-arn", role,
                                           "--role-session-name", "devlake-source", "--duration-seconds", "900",
                                           "--output", "json"], env=base_environment,
                                          stderr=subprocess.DEVNULL, text=True, timeout=30))
            credentials = response["Credentials"]
            if any(not isinstance(credentials.get(key), str) or not credentials[key] for key in
                   ("AccessKeyId", "SecretAccessKey", "SessionToken")):
                raise ValueError("selected source session is incomplete")
            session.update(AWS_ACCESS_KEY_ID=credentials["AccessKeyId"],
                           AWS_SECRET_ACCESS_KEY=credentials["SecretAccessKey"],
                           AWS_SESSION_TOKEN=credentials["SessionToken"])
        if not _matches(_identity(session, execute), account, role):
            raise ValueError("selected source role differs")
        return execute(list(command), env=session, stderr=subprocess.DEVNULL, text=True, timeout=90).strip()
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("selected source credentials or operation unavailable") from None


def preflight(environment=None, execute=subprocess.check_output):
    environment = dict(os.environ if environment is None else environment)
    _, _, roles = selection(environment)
    for label in roles:
        broker(label, "aws", "sts", "get-caller-identity", environment=environment, execute=execute)


if __name__ == "__main__":
    try:
        preflight()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("selected source OIDC identity unavailable", file=sys.stderr)
        sys.exit(1)
