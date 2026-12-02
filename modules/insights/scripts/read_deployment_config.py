"""Load nonsecret Insights deployment settings from one scoped SSM snapshot.

The protected GitHub OIDC role and region remain bootstrap selectors. Never
accept arbitrary environment keys, source revisions, or credentials from SSM.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


SETTINGS = {
    "ADP_CONTINUOUS_EMITTER_IMAGE": "ADP_INSIGHTS_CONTINUOUS_EMITTER_IMAGE",
    "ADP_CONTINUOUS_WORKER_IMAGE": "ADP_INSIGHTS_CONTINUOUS_WORKER_IMAGE",
    "ADP_CONTINUOUS_COLLECTOR_IMAGE": "ADP_INSIGHTS_CONTINUOUS_COLLECTOR_IMAGE",
    "ADP_CONTINUOUS_EMITTER_REVISION": "ADP_INSIGHTS_CONTINUOUS_EMITTER_REVISION",
    "ADP_CONTINUOUS_WORKER_REVISION": "ADP_INSIGHTS_CONTINUOUS_WORKER_REVISION",
    "ADP_CONTINUOUS_COLLECTOR_REVISION": "ADP_INSIGHTS_CONTINUOUS_COLLECTOR_REVISION",
    "ADP_CONTINUOUS_GATEWAY_IMAGE": "ADP_INSIGHTS_CONTINUOUS_GATEWAY_IMAGE",
    "ADP_CONTINUOUS_GATEWAY_REVISION": "ADP_INSIGHTS_CONTINUOUS_GATEWAY_REVISION",
    "ADP_CONTINUOUS_FRONTEND_RUN_ID": "ADP_INSIGHTS_CONTINUOUS_FRONTEND_RUN_ID",
    "ADP_CONTINUOUS_FRONTEND_RUN_ATTEMPT": "ADP_INSIGHTS_CONTINUOUS_FRONTEND_RUN_ATTEMPT",
    "ADP_CONTINUOUS_FRONTEND_REVISION": "ADP_INSIGHTS_CONTINUOUS_FRONTEND_REVISION",
    "ADP_CONTINUOUS_FRONTEND_DEFINITION_REVISION": "ADP_INSIGHTS_CONTINUOUS_FRONTEND_DEFINITION_REVISION",
    "ADP_CONTINUOUS_GATEWAY_WORKLOAD": "ADP_INSIGHTS_GATEWAY_WORKLOAD",
    "ADP_CONTINUOUS_SOURCE_CONFIG": "ADP_INSIGHTS_CONTINUOUS_SOURCE_CONFIG",
    "ADP_CONTINUOUS_CHECKS_SOURCE": "ADP_INSIGHTS_CONTINUOUS_CHECKS_SOURCE",
    "TF_VAR_insights_cell_id": "ADP_INSIGHTS_CELL_ID",
    "TF_VAR_insights_additional_cell_ids": "ADP_INSIGHTS_ADDITIONAL_CELL_IDS",
    "TF_VAR_insights_controller_tenant_id": "ADP_INSIGHTS_CONTROLLER_TENANT_ID",
    "TF_VAR_insights_continuous_iam_admitted": "ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED",
    "TF_VAR_deployment_role_boundaries": "ADP_INSIGHTS_ROLE_BOUNDARIES",
    "TF_VAR_insights_gateway_url": "ADP_INSIGHTS_GATEWAY_URL",
    "TF_VAR_insights_service_gateway_url": "ADP_INSIGHTS_SERVICE_GATEWAY_URL",
    "TF_VAR_insights_export_gateway_url": "ADP_INSIGHTS_EXPORT_GATEWAY_URL",
    "TF_VAR_insights_profile_url": "ADP_INSIGHTS_PROFILE_URL",
    "TF_VAR_insights_catalog_url": "ADP_INSIGHTS_CATALOG_URL",
    "TF_VAR_registry_https_addresses": "ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES",
    "TF_VAR_enable_worker_repository": "ADP_INSIGHTS_ENABLE_WORKER_REPOSITORY",
    "TF_VAR_enable_collector_repository": "ADP_INSIGHTS_ENABLE_COLLECTOR_REPOSITORY",
    "TF_VAR_insights_admission_enabled": "ADP_INSIGHTS_ADMISSION_ENABLED",
    "TF_VAR_insights_dataset_publication_enabled": "ADP_INSIGHTS_DATASET_PUBLICATION_ENABLED",
    "TF_VAR_insights_story_trace_enabled": "ADP_INSIGHTS_STORY_TRACE_ENABLED",
    "TF_VAR_worker_cursor_secret_name": "ADP_INSIGHTS_WORKER_CURSOR_SECRET_NAME",
}
BOOLEAN_SETTINGS = {
    "ADP_INSIGHTS_ENABLE_WORKER_REPOSITORY", "ADP_INSIGHTS_ENABLE_COLLECTOR_REPOSITORY",
    "ADP_INSIGHTS_ADMISSION_ENABLED", "ADP_INSIGHTS_DATASET_PUBLICATION_ENABLED",
    "ADP_INSIGHTS_STORY_TRACE_ENABLED",
    "ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED",
}
JSON_SETTINGS = {"ADP_INSIGHTS_ROLE_BOUNDARIES", "ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES"}
SERVICE_SETTINGS = {"ADP_INSIGHTS_SERVICE_GATEWAY_URL", "ADP_INSIGHTS_EXPORT_GATEWAY_URL"}
REGISTRATION_SETTINGS = {"ADP_INSIGHTS_CONTROLLER_TENANT_ID"}
IAM_ADMISSION_SETTINGS = {"ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED"}
STAGES = {"infra", "emitter", "worker", "distiller", "continuous", "disable-continuous", "verify"}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate configuration key")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def validate(parameter, *, account, region, environment, stage):
    name = f"/adp/{environment}/insights/deployment-config"
    if (not isinstance(parameter, dict)
            or parameter.get("Name") != name or parameter.get("Type") != "String"
            or parameter.get("ARN") != f"arn:aws:ssm:{region}:{account}:parameter{name}"
            or type(parameter.get("Version")) is not int or parameter["Version"] < 1):
        raise ValueError("Deployment parameter identity, type or version differs")
    raw = parameter.get("Value")
    if not isinstance(raw, str) or len(raw.encode()) > 8192:
        raise ValueError("Deployment configuration exceeds its bound")
    document = decode(raw)
    if (not isinstance(document, dict)
            or set(document) != {"schema_version", "account_id", "region", "environment", "settings"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["account_id"] != account or document["region"] != region
            or document["environment"] != environment):
        raise ValueError("Deployment configuration schema or target differs")
    settings = document["settings"]
    supported = set(SETTINGS.values())
    optional = SERVICE_SETTINGS | REGISTRATION_SETTINGS | IAM_ADMISSION_SETTINGS | {"ADP_INSIGHTS_ADDITIONAL_CELL_IDS"}
    if (not isinstance(settings, dict) or not supported - optional <= set(settings) <= supported
            or len(set(settings) & SERVICE_SETTINGS) not in {0, len(SERVICE_SETTINGS)}):
        raise ValueError("Deployment configuration must contain exactly the supported settings")
    # Existing snapshots can still run ordinary release stages while the new
    # service authorities are staged. Continuous release requires both URLs.
    settings = {**dict.fromkeys(SERVICE_SETTINGS | REGISTRATION_SETTINGS, ""),
                "ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED": "false", "ADP_INSIGHTS_ADDITIONAL_CELL_IDS": "[]", **settings}
    for key, value in settings.items():
        # GITHUB_ENV line framing must never be controlled by parameter values.
        if not isinstance(value, str) or not re.fullmatch(r"[ -~]{0,4096}", value):
            raise ValueError("Invalid single-line setting: " + key)
        if key in BOOLEAN_SETTINGS and value not in {"true", "false"}:
            raise ValueError("Invalid boolean setting: " + key)
        if key in JSON_SETTINGS and not isinstance(decode(value), dict):
            raise ValueError("Invalid JSON object setting: " + key)
        if key == "ADP_INSIGHTS_ADDITIONAL_CELL_IDS":
            cells = decode(value)
            if (not isinstance(cells, list) or len(cells) > 19
                    or any(not isinstance(cell, str) or not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,34}[a-z0-9])?", cell)
                           or cell in ("primary", settings.get("ADP_INSIGHTS_CELL_ID")) for cell in cells)
                    or len(set(cells)) != len(cells)):
                raise ValueError("Invalid additional collector cell IDs")
    if stage == "continuous":
        missing = [source for target, source in SETTINGS.items()
                   if (target.startswith("ADP_CONTINUOUS_") or source in SERVICE_SETTINGS) and not settings[source]]
        if missing:
            raise ValueError("Continuous configuration is incomplete: " + ", ".join(missing))
    # Semantic image, cell, network, source/evidence and admission checks remain
    # mandatory in the owning module and continuous preflight.
    receipt = {"parameter": name, "version": parameter["Version"],
               "sha256": hashlib.sha256(raw.encode()).hexdigest()}
    return {target: settings[source] for target, source in SETTINGS.items()}, receipt


def read_command(command):
    result = subprocess.run(command, capture_output=True, check=False, timeout=30)
    if result.returncode:
        raise ValueError("Cannot read deployment configuration with the protected AWS role")
    return result.stdout


def configure(env, read=read_command):
    account, region, environment, stage = (env[key] for key in (
        "ADP_ACCOUNT_ID", "AWS_REGION", "ADP_ENVIRONMENT", "ADP_STAGE"))
    if (not re.fullmatch(r"[0-9]{12}", account)
            or not re.fullmatch(r"[a-z]{2}-[a-z-]+-[0-9]+", region)
            or environment not in {"dev", "prod"} or stage not in STAGES):
        raise ValueError("Invalid deployment target")
    name = f"/adp/{environment}/insights/deployment-config"
    raw = read(("aws", "ssm", "get-parameter", "--name", name,
                "--region", region, "--output", "json"))
    if len(raw) > 65536:
        raise ValueError("Deployment parameter response exceeds its bound")
    settings, receipt = validate(decode(raw)["Parameter"], account=account, region=region,
                                 environment=environment, stage=stage)
    directory = Path(env["RUNNER_TEMP"]) / "insights-deployment-config"
    directory.mkdir(mode=0o700)
    path = directory / "receipt.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(json.dumps(receipt, sort_keys=True) + "\n")
    # Validate the entire snapshot before exporting even one setting. No fallback
    # to GitHub variables or inherited configuration when AWS reads fail.
    with open(env["GITHUB_ENV"], "a") as output:
        output.write("".join(f"{key}={value}\n" for key, value in settings.items()))
    return receipt


if __name__ == "__main__":
    try:
        result = configure(os.environ)
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        # Do not echo parameter values, endpoints or command stderr into logs.
        sys.exit("Insights AWS deployment configuration is unavailable, invalid or incomplete")
    print(f"Loaded Insights AWS deployment configuration version {result['version']}")
