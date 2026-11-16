"""Shared operator identity and saved-plan fences for Product source installers."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def write_private(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, indent=2) + "\n")
    path.chmod(0o600)


def aws(*arguments, environment=None):
    result = subprocess.run(
        ["aws", *arguments, "--output", "json"],
        env=environment,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(
            "Cannot verify the selected operator identity; check its STS and IAM GetRole read access"
        )
    return json.loads(result.stdout)


def active_operator(account, environment=None):
    """Resolve the original IAM role, including its path, from the active session."""
    principal = aws("sts", "get-caller-identity", environment=environment)
    match = re.fullmatch(
        rf"arn:aws:sts::{re.escape(account)}:assumed-role/([^/]+)/[^/]+",
        principal.get("Arn", ""),
    )
    if principal.get("Account") != account or not match:
        raise ValueError(
            "Active operator must be an assumed IAM role in the explicitly selected Product account"
        )
    role = aws("iam", "get-role", "--role-name", match[1], environment=environment).get(
        "Role", {}
    )
    if (
        role.get("RoleName") != match[1]
        or not re.fullmatch(
            rf"arn:aws:iam::{re.escape(account)}:role/[A-Za-z0-9+=,.@_/-]+",
            role.get("Arn", ""),
        )
        or not role["Arn"].endswith("/" + match[1])
    ):
        raise ValueError(
            "Active session does not resolve to the selected account's original IAM role"
        )
    return {
        "account_id": account,
        "principal_arn": principal["Arn"],
        "role_arn": role["Arn"],
    }


def select_operator(config, active=False):
    selected = dict(config)
    if active:
        selected["role_arn"] = active_operator(selected["account_id"])["role_arn"]
    return selected


def stamp_plan(receipt, config, planfile):
    return {
        **receipt,
        "configuration_sha256": sha256(encoded(config).encode()).hexdigest(),
        "plan_sha256": sha256(planfile.read_bytes()).hexdigest(),
    }


def saved_receipt(directory, config, planfile):
    receipt = json.loads((directory / "receipt.json").read_text())
    expected = stamp_plan({}, config, planfile)
    if receipt.get("result") != "planned" or any(
        receipt.get(key) != value for key, value in expected.items()
    ):
        raise ValueError(
            "Saved source plan differs from its selected operator/configuration or retained bytes; plan again"
        )
    return receipt


def required_roles(config, service):
    selected = config["selection"]
    fields = [selected[field] for field in ("tenant_id", "product_id", "project_id")]
    if service == "well_architected":
        scope = sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()[
            :16
        ]
        source = "ADP-WellArchitected-" + scope
    else:
        scope = sha256(":".join(fields).encode()).hexdigest()[:16]
        source = "continuum/integrations/ADP-Continuum-" + scope
    prefix = f"arn:aws:iam::{config['account_id']}:role/"
    return [prefix + source, prefix + selected["connection_role_name"]]


def diagnose_failure(directory, config, service):
    path = directory / "failure-receipt.json"
    if not path.exists():
        return None
    receipt = json.loads(path.read_text())
    category = receipt.get("category")
    if category not in {"access_denied", "native_service_access_denied"}:
        return None
    receipt.update(
        operator_role_arn=config["role_arn"],
        selected_role_arns=required_roles(config, service),
    )
    if service == "security_continuum" and config["selection"].get("connection_policy_mode") == "managed":
        selected = config["selection"]
        scope = sha256(":".join(selected[field] for field in ("tenant_id", "product_id", "project_id")).encode()).hexdigest()[:16]
        receipt["selected_policy_arns"] = [f"arn:aws:iam::{config['account_id']}:policy/adp/l5/adp-continuum-{scope}"]
    if category == "native_service_access_denied":
        receipt["next_action"] = (
            "Verify AWS Continuum eligibility in the selected account and Region, "
            "the selected operator's native-service permissions, and the integration "
            "source-role trust and bucket requirements. Retain the AWS request ID "
            "and submission journal for diagnosis, and preserve its retry restrictions."
        )
    else:
        receipt.update(
            category="source_bootstrap_authority_missing",
            next_action="An administrator must provision or grant initial provisioning access to these exact roles "
            "and their selected inline or managed policies and attachment, including any explicit-deny exceptions. "
            "The installer cannot grant itself authority; normal Gateway, worker and L5 release roles remain unchanged.",
        )
    write_private(path, receipt)
    return receipt


def main(deploy, args, service):
    os.umask(0o077)
    try:
        deploy(args)
    except Exception as error:
        denied = (getattr(error, "response", {}).get("Error") or {}).get("Code") in {
            "AccessDenied",
            "AccessDeniedException",
            "UnauthorizedOperation",
        }
        if not denied and not str(error).startswith("Terraform "):
            raise
        config = select_operator(
            json.loads(args.config.read_text()), getattr(args, "active_operator", False)
        )
        directory = args.receipt_dir.resolve()
        if denied:
            actions = sorted(
                set(
                    re.findall(
                        r"not authorized to perform:\s*([a-z0-9-]+:[A-Za-z0-9]+)",
                        str(error),
                    )
                )
            )
            operation = getattr(error, "operation_name", None)
            native = service == "security_continuum" and operation in {
                "ListIntegrations",
                "CreateIntegration",
                "GetIntegration",
            }
            if native:
                actions = ["continuum:" + operation]
            metadata = (getattr(error, "response", {}) or {}).get(
                "ResponseMetadata", {}
            )
            write_private(
                directory / "failure-receipt.json",
                {
                    "schema_version": 1,
                    "result": "failed",
                    "category": "native_service_access_denied"
                    if native
                    else "access_denied",
                    "phase": "native_integration" if native else "source_prerequisites",
                    "service": service,
                    "actions": actions,
                    "operation": operation,
                    "aws_request_id": metadata.get("RequestId"),
                    "http_status": metadata.get("HTTPStatusCode"),
                },
            )
        diagnosis = diagnose_failure(directory, config, service)
        if diagnosis:
            raise SystemExit(
                diagnosis["category"]
                + ": "
                + ", ".join(diagnosis.get("actions", []))
                + ". "
                + diagnosis["next_action"]
                + " Private receipt: "
                + str(args.receipt_dir / "failure-receipt.json")
            ) from None
        raise
