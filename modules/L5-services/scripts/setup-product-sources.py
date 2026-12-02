#!/usr/bin/env python3
"""Install selected Product source roles with the active operator, outside L5 release authority."""

import argparse
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "l5_source_operator", SCRIPTS / "source-operator.py"
)
OPERATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(OPERATOR)
DRIVERS = {
    "well_architected": "deploy-well-architected-sources.py",
    "security_continuum": "deploy-security-continuum.py",
}
PROTECTED = {
    "well_architected": "ADP_L5_WELL_ARCHITECTED_SOURCE_CONFIG_JSON",
    "security_continuum": "ADP_L5_SECURITY_CONTINUUM_CONFIG_JSON",
}
COMMON = {
    "tenant_id",
    "product_id",
    "project_id",
    "source_connection_id",
    "connection_role_name",
    "source_bucket",
}


def driver(service):
    spec = importlib.util.spec_from_file_location(
        "l5_source_" + service, SCRIPTS / DRIVERS[service]
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate(config, platform_account=None, environment=None):
    required = {
        "schema_version",
        "environment",
        "platform_account_id",
        "product_account_id",
        "region",
        "state_bucket",
        "selection",
        "services",
    }
    if (
        not isinstance(config, dict)
        or required - set(config)
        or set(config) - required - {"operator_profile", "github"}
        or config["schema_version"] != 1
        or config["environment"] not in {"dev", "test", "prod"}
        or any(
            not re.fullmatch(r"[0-9]{12}", config[field])
            for field in ("platform_account_id", "product_account_id")
        )
        or platform_account is not None
        and platform_account != config["platform_account_id"]
        or environment is not None
        and environment != config["environment"]
    ):
        raise ValueError(
            "Select the explicit platform account, Product account and deployment environment"
        )
    if config["product_account_id"] != config["platform_account_id"] and not config.get(
        "operator_profile"
    ):
        raise ValueError(
            "A different Product account requires an explicit operator_profile; platform credentials are never reused implicitly"
        )
    if "operator_profile" in config and not re.fullmatch(
        r"[A-Za-z0-9_+=,.@-]{1,128}", config["operator_profile"]
    ):
        raise ValueError("Select an explicit named Product-account operator profile")
    if (
        not isinstance(config["selection"], dict)
        or set(config["selection"]) != COMMON
        or any(
            not isinstance(value, str) or not value
            for value in config["selection"].values()
        )
    ):
        raise ValueError(
            "Select one exact Product, project, source connection, connection role and existing archive"
        )
    if (
        not isinstance(config["services"], dict)
        or not config["services"]
        or set(config["services"]) - DRIVERS.keys()
    ):
        raise ValueError(
            "Select well_architected and/or security_continuum source setup"
        )
    for service, options in config["services"].items():
        expected = {"external_id"} if service == "security_continuum" else set()
        optional = {"connection_policy_mode"} if service == "security_continuum" else set()
        if not isinstance(options, dict) or expected - set(options) or set(options) - expected - optional:
            raise ValueError(
                "Select only the Continuum external ID and optional connection policy mode"
            )
    if "github" in config:
        github = config["github"]
        if (
            not isinstance(github, dict)
            or set(github) != {"repository", "environment", "operator_role_arn"}
            or not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github["repository"]
            )
            or github["environment"] != "adp-gateway-deploy-" + config["environment"]
            or not re.fullmatch(
                rf"arn:aws:iam::{config['product_account_id']}:role/[A-Za-z0-9+=,.@_/-]+",
                github["operator_role_arn"],
            )
        ):
            raise ValueError(
                "Optional GitHub publication needs an explicit existing protected environment and Product-account OIDC operator role"
            )
    # Validate every source-specific input before identity calls or Terraform.
    compile_configs(
        config, f"arn:aws:iam::{config['product_account_id']}:role/validation-only"
    )
    return config


def compile_configs(config, role_arn):
    result = {}
    for service, options in config["services"].items():
        selected = {
            **config["selection"],
            **options,
            "account_id": config["product_account_id"],
            "region": config["region"],
        }
        if service == "well_architected":
            selected.pop("source_connection_id")
        value = {
            "schema_version": 1,
            "environment": config["environment"],
            "account_id": config["product_account_id"],
            "region": config["region"],
            "state_bucket": config["state_bucket"],
            "role_arn": role_arn,
            "selection": selected,
        }
        driver(service).validate(value)
        result[service] = value
    return result


def operator_environment(config):
    environment = dict(os.environ)
    if config.get("operator_profile"):
        for key in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_SECURITY_TOKEN",
            "AWS_ROLE_ARN",
            "AWS_WEB_IDENTITY_TOKEN_FILE",
            "AWS_ROLE_SESSION_NAME",
        ):
            environment.pop(key, None)
        environment["AWS_PROFILE"] = environment["AWS_DEFAULT_PROFILE"] = config[
            "operator_profile"
        ]
    environment["AWS_REGION"] = environment["AWS_DEFAULT_REGION"] = config["region"]
    environment["PYTHONPATH"] = (
        str(SCRIPTS.parent / "src") + os.pathsep + environment.get("PYTHONPATH", "")
    )
    return environment


def runtime_python(directory, services):
    if "security_continuum" not in services:
        return sys.executable
    runtime = directory / ".runtime"
    executable = runtime / "bin/python"
    lock = SCRIPTS.parent / "requirements-security.lock"
    digest = sha256(lock.read_bytes()).hexdigest()
    marker = runtime / "requirements.sha256"
    if executable.is_file() and marker.is_file() and marker.read_text() == digest:
        return str(executable)
    commands = [
        [sys.executable, "-m", "venv", str(runtime)],
        [str(executable), "-m", "pip", "install", "--require-hashes", "-r", str(lock)],
    ]
    for command in commands:
        result = subprocess.run(command, text=True, capture_output=True)
        with (directory / "runtime.log").open("a") as output:
            output.write(result.stdout + result.stderr)
        if result.returncode:
            raise RuntimeError(
                "Source installer SDK setup failed; inspect the private runtime.log"
            )
    marker.write_text(digest)
    return str(executable)


def run_driver(service, action, config_path, receipt_dir, environment, executable=None):
    failure = receipt_dir / "failure-receipt.json"
    # An earlier access denial must not misclassify a later validation failure.
    failure.unlink(missing_ok=True)
    result = subprocess.run(
        [
            executable or sys.executable,
            str(SCRIPTS / DRIVERS[service]),
            action,
            "--config",
            str(config_path),
            "--receipt-dir",
            str(receipt_dir),
        ],
        env=environment,
        text=True,
        capture_output=True,
    )
    # Terraform output and native/provider identifiers remain in private storage.
    log = receipt_dir / "driver.log"
    log.write_text(result.stdout + result.stderr)
    log.chmod(0o600)
    if result.returncode:
        diagnosis = json.loads(failure.read_text()) if failure.exists() else {}
        raise RuntimeError(
            f"{service}: {diagnosis.get('category', 'source_setup_failed')}. "
            + diagnosis.get(
                "next_action", "Inspect the private driver log before retrying."
            )
            + f" Private log: {log}"
        )
    return json.loads((receipt_dir / "receipt.json").read_text())


def settings(config, receipts):
    result = {
        "platform_account_id": config["platform_account_id"],
        "product_account_id": config["product_account_id"],
        "region": config["region"],
        "product_id": config["selection"]["product_id"],
        "project_id": config["selection"]["project_id"],
        "source_connection_id": config["selection"]["source_connection_id"],
        "services": {},
    }
    for service, receipt in receipts.items():
        if receipt.get("result") != "applied":
            raise ValueError(
                "Only applied source prerequisites may produce service setup inputs"
            )
        if service == "well_architected":
            outputs = receipt["outputs"]
            result["services"][service] = {
                "execution_role_arn": outputs["execution_role_arn"]["value"],
                "source_bucket": outputs["source_bucket"]["value"],
                "region": config["region"],
            }
        else:
            result["services"]["security"] = {"continuum": receipt["continuum"]}
    return result


def github_target(config):
    github = config.get("github")
    if not github:
        raise ValueError(
            "GitHub publication requires an explicitly selected pre-provisioned OIDC operator role"
        )
    target = ["--repo", github["repository"], "--env", github["environment"]]
    existing = subprocess.run(
        ["gh", "variable", "get", "ADP_L5_SOURCE_DEPLOY_ROLE_ARN", *target],
        text=True,
        capture_output=True,
    )
    if existing.returncode or existing.stdout.strip() != github["operator_role_arn"]:
        raise ValueError(
            "Protected OIDC source operator selection is missing or differs; local operator credentials are never published as OIDC"
        )
    return target


def publish_github(config):
    target = github_target(config)
    github = config["github"]
    for service, compiled in compile_configs(
        config, github["operator_role_arn"]
    ).items():
        # Continuum includes the dedicated external ID; keep it in an environment
        # secret. WA contains references only and retains its variable contract.
        kind = "secret" if service == "security_continuum" else "variable"
        subprocess.run(
            ["gh", kind, "set", PROTECTED[service], *target],
            input=OPERATOR.encoded(compiled),
            text=True,
            capture_output=True,
            check=True,
        )


def setup(args):
    config = validate(
        json.loads(args.config.read_text()), args.platform_account, args.environment
    )
    if args.action == "validate":
        return {
            "result": "validated",
            "services": list(config["services"]),
            "identity_verified": False,
        }
    if args.publish_github and args.action != "apply":
        raise ValueError("Publish protected configuration only after successful apply")
    if args.publish_github:
        github_target(config)
    environment = operator_environment(config)
    operator = OPERATOR.active_operator(config["product_account_id"], environment)
    compiled = compile_configs(config, operator["role_arn"])
    directory = args.receipt_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = directory / "setup-receipt.json"
    target = {
        key: config[key]
        for key in (
            "environment",
            "platform_account_id",
            "product_account_id",
            "region",
        )
    }
    target.update(
        {
            key: config["selection"][key]
            for key in ("tenant_id", "product_id", "project_id")
        }
    )
    if previous.exists():
        retained = json.loads(previous.read_text())
        if retained.get("target") != target:
            raise ValueError(
                "Source setup receipt directory belongs to another selected Product target"
            )
    receipt = {
        "schema_version": 1,
        "result": "planning",
        "platform_account_id": config["platform_account_id"],
        "product_account_id": config["product_account_id"],
        "operator": operator,
        "services": {},
        "native_assessment_started": False,
        "github_published": False,
        "target": target,
    }
    OPERATOR.write_private(previous, receipt)
    try:
        executable = runtime_python(directory, compiled)
        # Validate all inputs and plans before applying the first selected root.
        for service, value in compiled.items():
            private = directory / service
            OPERATOR.write_private(private / "config.json", value)
            receipt["services"][service] = run_driver(
                service,
                "plan",
                private / "config.json",
                private,
                environment,
                executable,
            )
        receipt["result"] = "planned"
        OPERATOR.write_private(previous, receipt)
        if args.action == "apply":
            for service in compiled:
                private = directory / service
                receipt["services"][service] = run_driver(
                    service,
                    "apply-saved",
                    private / "config.json",
                    private,
                    environment,
                    executable,
                )
                OPERATOR.write_private(previous, receipt)
            OPERATOR.write_private(
                directory / "service-settings.json",
                settings(config, receipt["services"]),
            )
            receipt["result"] = "applied"
            if args.publish_github:
                publish_github(config)
                receipt["github_published"] = True
            OPERATOR.write_private(previous, receipt)
    except Exception:
        receipt["result"] = "failed"
        OPERATOR.write_private(previous, receipt)
        raise
    # The combined private receipt retains identities; normal setup output gives
    # only the result and paths. No external ID or provider secret is printed.
    return {
        "result": receipt["result"],
        "services": list(compiled),
        "receipt": str(previous),
        "service_settings": str(directory / "service-settings.json")
        if receipt["result"] == "applied"
        else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate", "plan", "apply"])
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--platform-account")
    parser.add_argument("--environment")
    parser.add_argument(
        "--receipt-dir", type=Path, default=Path.home() / ".adp-private/l5-source-setup"
    )
    parser.add_argument("--publish-github", action="store_true")
    os.umask(0o077)
    print(json.dumps(setup(parser.parse_args())))


if __name__ == "__main__":
    main()
