"""Read non-secret workflow settings from SSM under the existing OIDC role."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

PROFILES = {
    "superplane-build": "trusted-build",
    "superplane-deploy": "skypilot-trusted-deployment",
    "superplane-infra": "trusted-deployment",
    "checks": "trusted-checks",
}
KEYS = {
    "superplane-build": {
        "ADP_STATE_BUCKET",
        "ADP_SUPERPLANE_EXECUTOR_PROJECT",
        "ADP_SUPERPLANE_SKYPILOT_PROJECT",
        "ADP_SUPERPLANE_PYTHON_IMAGE",
        "ADP_SUPERPLANE_EXECUTOR_PYTHON_IMAGE",
    },
    "superplane-deploy": {"SUPERPLANE_DEV_INSTALL_ENV_S3_URI"},
    "superplane-infra": set(),
    "checks": {"ADP_SMOKE_REFRESH_TOKEN_ARN", "ADP_PRODUCT_SMOKE_FIXTURE_ARN"},
}


def aws(region, *args):
    return json.loads(
        subprocess.check_output(
            ["aws", "--region", region, *args, "--output", "json"],
            text=True,
        )
    )


def target(profile, environment, region, account):
    if profile not in PROFILES or not re.fullmatch(
        r"[a-z][a-z0-9-]{0,30}", environment
    ):
        raise ValueError("Invalid workflow profile or environment")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region):
        raise ValueError("Invalid AWS region")
    if not re.fullmatch(r"[0-9]{12}", account):
        raise ValueError("Invalid AWS account")
    role = f"arn:aws:iam::{account}:role/adp-{environment}-{PROFILES[profile]}"
    prefix = "superplane" if profile.startswith("superplane-") else "automation"
    parameter = f"/adp/{environment}/{prefix}/workflow-config/{profile}"
    return role, parameter


def validate(document, *, profile, environment, region, account, repository):
    role, _ = target(profile, environment, region, account)
    expected = {
        "schema_version": 1,
        "profile": profile,
        "environment": environment,
        "region": region,
        "account_id": account,
        "repository": repository,
        "role_arn": role,
    }
    if not isinstance(document, dict) or set(document) != set(expected) | {"values"}:
        raise ValueError("Invalid workflow configuration schema")
    if any(document[key] != value for key, value in expected.items()):
        raise ValueError(
            "AWS workflow configuration does not match the selected target"
        )
    values = document["values"]
    if not isinstance(values, dict) or not set(values) <= KEYS[profile]:
        raise ValueError("Unrecognized workflow setting")
    if any(
        not isinstance(v, str) or any(ord(c) < 32 or ord(c) == 127 for c in v)
        for v in values.values()
    ):
        raise ValueError("Workflow settings must be single-line non-secret strings")
    result = {
        **dict.fromkeys(KEYS[profile], ""),
        **values,
        "ADP_ACCOUNT_ID": account,
        "ADP_DEPLOY_REGION": region,
    }
    role_key = {
        "superplane-build": "ADP_BUILD_ROLE_ARN",
        "superplane-deploy": "ADP_DEPLOY_ROLE_ARN",
        "superplane-infra": "ADP_DEPLOY_ROLE_ARN",
        "checks": "ADP_CHECKS_ROLE_ARN",
    }[profile]
    result[role_key] = role
    return result


def write_values(path, values):
    with Path(path).open("a") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("bootstrap", "read"))
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--account-id", default="")
    args = parser.parse_args()
    identity = aws(args.region, "sts", "get-caller-identity")
    account = args.account_id or identity["Account"]
    role, parameter = target(args.profile, args.environment, args.region, account)
    if args.command == "bootstrap":
        # Discovery uses only STS metadata. It never reads SSM or grants the
        # runner deployment rights; the next step must exchange GitHub OIDC.
        write_values(
            os.environ["GITHUB_OUTPUT"],
            {"account_id": account, "role_arn": role, "region": args.region},
        )
        return
    if identity["Account"] != account or not identity["Arn"].startswith(
        f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[1]}/"
    ):
        raise ValueError("SSM configuration requires the selected trusted OIDC role")
    response = aws(args.region, "ssm", "get-parameter", "--name", parameter)
    record = response["Parameter"]
    if record["Type"] != "String":
        raise ValueError("Workflow configuration must not contain secret material")
    values = validate(
        json.loads(record["Value"]),
        profile=args.profile,
        environment=args.environment,
        region=args.region,
        account=account,
        repository=os.environ["GITHUB_REPOSITORY"],
    )
    write_values(os.environ["GITHUB_ENV"], values)
    write_values(
        os.environ["GITHUB_OUTPUT"],
        {"parameter": parameter, "version": str(record["Version"])},
    )
    print(f"Loaded {args.profile} settings from SSM version {record['Version']}")


if __name__ == "__main__":
    main()
