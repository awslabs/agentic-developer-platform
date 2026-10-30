#!/usr/bin/env python3
"""Install the pinned L5 service infrastructure for one protected environment.

The publication step writes one immutable versioned manifest; this installer
reads back that exact object version, turns it into the Terraform variables of
the reviewed module and applies them against the reviewed remote state. Provider
identities, variable values and plan detail stay in a private deployment log.
Only sanitized Terraform error titles and missing *names* reach the public
workflow log, so a failed install stays diagnosable without publishing the
selected private target.

Inputs come from the protected environment: ``RELEASE_BUCKET``, the reviewed
source revision, ``WHEEL_DIGEST`` and ``MANIFEST_VERSION`` identify the
publication, and ``L5_INFRA_CONFIG_JSON`` holds the private installation
bindings. No human approval input is accepted and nothing is destroyed: a plan
containing deletions stops the install and retains the private receipt.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DIRECTORIES = {
    "security": "modules/L5-services/infra/security",
    "devops": "modules/L5-services/infra",
}
# Private installation bindings. The selected platform supplies the values; this
# installer reports only their names so a misconfigured target stays diagnosable.
PRIVATE_VARIABLES = (
    "vpc_id",
    "private_subnet_ids",
    "db_security_group_id",
    "endpoint_security_group_id",
    "db_port",
    "permissions_boundary_arn",
    "worker_factory",
)
# The storage prefix is a publication compatibility name: both services install
# these same package bytes, so changing it would break pinned rollback refs.
PREFIX = "l5/security/{revision}/{wheel}"
HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
REVISION = re.compile(r"^[0-9a-f]{40}$")
ERROR_TITLE = re.compile(r"Error:\s*(.+)")


def write_private(path, document):
    """Write one owner-readable JSON document outside the public log."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())


def aws_json(*arguments):
    return json.loads(subprocess.check_output(
        ["aws", *arguments, "--output", "json"], timeout=300, text=True))


def account_identity():
    return subprocess.check_output(
        ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"],
        timeout=300, text=True,
    ).strip()


def code_hash(digest):
    """Terraform compares Lambda code by base64 digest, not by hex."""
    if not HEX_DIGEST.match(digest or ""):
        raise SystemExit("the published worker archive digest must be a hex SHA-256")
    return base64.b64encode(bytes.fromhex(digest)).decode()


def source_revision(environment):
    for name in ("ADP_SOURCE_REVISION", "L5_CHECKOUT_REVISION", "REVIEWED_SOURCE_SHA", "GITHUB_SHA"):
        value = environment.get(name) or ""
        if REVISION.match(value):
            return value
    return ""


def publication(environment, artifacts=None):
    """Read back the pinned publication this install is allowed to use."""
    if artifacts:
        return json.loads(Path(artifacts).read_bytes())
    bucket = environment.get("RELEASE_BUCKET") or ""
    revision = source_revision(environment)
    wheel = environment.get("WHEEL_DIGEST") or ""
    manifest_version = environment.get("MANIFEST_VERSION") or ""
    missing = [name for name, value in (
        ("RELEASE_BUCKET", bucket), ("ADP_SOURCE_REVISION", revision),
        ("WHEEL_DIGEST", wheel), ("MANIFEST_VERSION", manifest_version),
    ) if not value]
    if missing:
        raise SystemExit("the install step needs the published release pins: " + ", ".join(missing))
    if not HEX_DIGEST.match(wheel):
        raise SystemExit("WHEEL_DIGEST must be the published hex SHA-256 of the shared wheel")
    prefix = PREFIX.format(revision=revision, wheel=wheel)
    key = f"{prefix}/manifest.json"
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "manifest.json"
        observed = aws_json("s3api", "get-object", "--bucket", bucket, "--key", key,
                            "--version-id", manifest_version, str(target))
        if observed.get("VersionId") != manifest_version:
            raise SystemExit("the pinned release manifest version is not the published object")
        manifest = json.loads(target.read_bytes())
    if manifest.get("source_sha") != revision or manifest.get("wheel_sha256") != wheel:
        raise SystemExit("the pinned release manifest describes another publication")
    absent = [name for name in ("archive_sha256", "archive_version", "wheel_version")
              if not manifest.get(name)]
    if absent:
        raise SystemExit("the published manifest is missing " + ", ".join(absent))
    return {
        "source_revision": revision,
        "bucket": bucket,
        "manifest": {"key": key, "version_id": manifest_version},
        "artifacts": {
            "wheel": {"key": f"{prefix}/wheel.whl",
                      "version_id": manifest["wheel_version"], "sha256": wheel},
            "archive": {"key": f"{prefix}/workers.zip",
                        "version_id": manifest["archive_version"],
                        "sha256": manifest["archive_sha256"]},
        },
    }


def verify_published_archive(artifacts):
    """Confirm the pinned worker archive version is the published object."""
    archive = artifacts["artifacts"]["archive"]
    observed = aws_json(
        "s3api", "head-object", "--bucket", artifacts["bucket"],
        "--key", archive["key"], "--version-id", archive["version_id"],
    )
    if observed.get("VersionId") != archive["version_id"]:
        raise SystemExit("the pinned worker archive version is not the published object")


def service_configuration(config, service):
    """Merge the shared private installation object with its service section."""
    if not isinstance(config, dict) or not config:
        raise SystemExit(
            "the private installation configuration is absent; configure the protected "
            "L5_INFRA_CONFIG_JSON for this environment before installing"
        )
    selected = (config.get("services") or {}).get(service) or {}
    merged = {name: value for name, value in config.items()
              if name not in {"services", "backend"}}
    merged.update(selected)
    return merged


def install_variables(service, config, artifacts, environment):
    """Return the Terraform variables for one installed service."""
    selected = service_configuration(config, service)
    missing = [name for name in PRIVATE_VARIABLES if selected.get(name) in (None, "", [], {})]
    if missing:
        raise SystemExit(
            "the private installation configuration is missing required variables: "
            + ", ".join(missing)
        )
    archive = artifacts["artifacts"]["archive"]
    variables = {name: selected[name] for name in PRIVATE_VARIABLES}
    variables.update(
        environment=environment,
        worker_artifact_bucket=artifacts["bucket"],
        worker_artifact_key=archive["key"],
        worker_artifact_version=archive["version_id"],
        worker_artifact_sha256=code_hash(archive["sha256"]),
    )
    worker_environment = selected.get("worker_environment")
    if worker_environment:
        variables["worker_environment"] = dict(worker_environment)
    return variables


def reviewed_backend(service, environment):
    """Read the reviewed remote state settings for this installed module."""
    relative = f"environments/{environment}/modules/l5-{service}-backend.tfvars"
    path = ROOT / relative
    if not path.is_file():
        raise SystemExit(f"the reviewed remote state configuration {relative} is absent")
    settings = {}
    for line in path.read_text().splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        name, value = line.split("=", 1)
        settings[name.strip()] = value.strip().strip('"')
    if not settings.get("bucket") or not settings.get("key"):
        raise SystemExit(f"{relative} needs the state bucket and key")
    return settings


def backend_arguments(service, environment, config, account_id):
    """Resolve shared locked state without printing the selected identities."""
    declared = config.get("backend") or {}
    override = declared if {"bucket", "key"} & set(declared) else (declared.get(service) or {})
    settings = {**reviewed_backend(service, environment), **override}
    return [
        f"-backend-config={name}={str(value).replace('ACCOUNT_ID', account_id)}"
        for name, value in sorted(settings.items())
    ]


def error_titles(output, limit=8):
    """Return sanitized Terraform error titles for the public workflow log."""
    titles = []
    for line in output.splitlines():
        found = ERROR_TITLE.search(line.replace("│", " "))
        if not found:
            continue
        title = found.group(1).strip()[:200]
        if title and title not in titles:
            titles.append(title)
    return titles[:limit] or ["Terraform reported no error title; read the private deployment log"]


def terraform(service, args, directory, environment):
    """Run one Terraform step, retaining its whole output in the private log."""
    result = subprocess.run(
        ["terraform", f"-chdir={directory}", *args],
        capture_output=True, text=True, timeout=3600, check=False,
    )
    log = Path(environment["L5_PRIVATE_LOG"])
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as sink:
        sink.write(f"$ terraform {args[0]}\n{result.stdout}\n{result.stderr}\n")
        sink.flush()
        os.fsync(sink.fileno())
    if result.returncode != 0:
        for title in error_titles(result.stdout + result.stderr):
            print(f"::error::terraform {args[0]} for {service}: {title}")
        raise RuntimeError(f"Terraform {args[0]} failed for {service}; see private deployment log")
    return result.stdout


def removals(planned):
    return [
        change.get("address", "")
        for change in planned.get("resource_changes", [])
        if "delete" in (change.get("change") or {}).get("actions", [])
    ]


def receipt(service, environment, artifacts, account_id, installed, detail):
    return {
        "schema_version": 1,
        "service": service,
        "environment": environment,
        "account": account_id,
        "region": os.environ.get("L5_TARGET_REGION", ""),
        "source_revision": artifacts.get("source_revision", ""),
        "definition_revision": os.environ.get("ADP_DEFINITION_REVISION", ""),
        "correlation": os.environ.get("ADP_CORRELATION", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "manifest": artifacts.get("manifest", {}),
        "artifacts": artifacts.get("artifacts", {}),
        "installed": installed,
        **detail,
    }


def deploy(args):
    config = json.loads(os.environ.get("L5_INFRA_CONFIG_JSON") or "{}")
    artifacts = publication(os.environ, args.artifacts)
    environment = args.environment or os.environ.get("L5_ENVIRONMENT") or ""
    if not environment:
        raise SystemExit("L5_ENVIRONMENT must name the protected target")
    requested = args.service or os.environ.get("L5_INSTALL_SERVICES") or os.environ.get("L5_SERVICE", "")
    services = [name.strip() for name in requested.split(",") if name.strip()]
    if not services:
        raise SystemExit("L5_INSTALL_SERVICES must name at least one installed service")
    verify_published_archive(artifacts)
    account_id = account_identity()
    workspace = Path(args.workspace)
    for service in services:
        if service not in DIRECTORIES:
            raise SystemExit(f"{service} is not an installable L5 service")
        directory = ROOT / DIRECTORIES[service]
        private_root = workspace / service
        private_root.mkdir(parents=True, exist_ok=True)
        os.chmod(private_root, 0o700)
        installation = {**os.environ, "L5_PRIVATE_LOG": str(private_root / "deployment.log")}
        varfile = private_root / "install.tfvars.json"
        planfile = private_root / "install.tfplan"
        write_private(varfile, install_variables(service, config, artifacts, environment))
        terraform(service, ["init", "-input=false", "-reconfigure",
                            *backend_arguments(service, environment, config, account_id)],
                  directory, installation)
        terraform(service, ["validate", "-no-color"], directory, installation)
        terraform(service, ["plan", "-input=false", "-lock-timeout=5m",
                            f"-var-file={varfile}", f"-out={planfile}"], directory, installation)
        planned = json.loads(terraform(
            service, ["show", "-json", "-no-color", str(planfile)], directory, installation))
        detail = {"plan_sha256": hashlib.sha256(planfile.read_bytes()).hexdigest()}
        deletions = removals(planned)
        receipt_path = workspace / "receipts" / service / f"{service}-receipt.json"
        if deletions:
            write_private(receipt_path, receipt(service, environment, artifacts, account_id,
                                                False, {**detail, "retained_resources": deletions}))
            raise SystemExit(
                f"the {service} plan would remove {len(deletions)} retained resources; "
                "a reviewed drain and authoritative readback are required before any removal"
            )
        terraform(service, ["apply", "-input=false", "-lock-timeout=5m", "-auto-approve",
                            str(planfile)], directory, installation)
        outputs = json.loads(terraform(service, ["output", "-json"], directory, installation))
        write_private(receipt_path, receipt(
            service, environment, artifacts, account_id, True,
            {**detail, "outputs": {name: value.get("value") for name, value in outputs.items()}}))
        print(f"installed the pinned {service} infrastructure; "
              "its private receipt retains the selected identity")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", default="",
                        help="optional publication readback; the pinned manifest is read otherwise")
    parser.add_argument("--service", "--services", default="",
                        help="installed services; defaults to L5_INSTALL_SERVICES")
    parser.add_argument("--environment", default="",
                        help="protected target; defaults to L5_ENVIRONMENT")
    parser.add_argument("--workspace",
                        default=str(Path(os.environ.get("RUNNER_TEMP", ".")) / "l5-infrastructure"),
                        help="private workspace for variables, plans, logs and receipts")
    args, unknown = parser.parse_known_args()
    if unknown:
        sys.stderr.write("ignoring unrecognised install arguments: %s\n" % " ".join(unknown))
    deploy(args)


if __name__ == "__main__":
    main()
