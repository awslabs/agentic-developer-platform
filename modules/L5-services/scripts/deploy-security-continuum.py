#!/usr/bin/env python3
"""Install only the reviewed Continuum source prerequisites under operator authority."""
import argparse
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re

SCRIPT = Path(__file__).with_name("deploy-infra.py")
SPEC = importlib.util.spec_from_file_location("l5_infra", SCRIPT)
INFRA = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INFRA)
OPERATOR_SPEC = importlib.util.spec_from_file_location("l5_source_operator", Path(__file__).with_name("source-operator.py"))
OPERATOR = importlib.util.module_from_spec(OPERATOR_SPEC)
OPERATOR_SPEC.loader.exec_module(OPERATOR)
SUBMISSION_SPEC = importlib.util.spec_from_file_location("continuum_submission", Path(__file__).with_name("continuum-submission.py"))
SUBMISSION = importlib.util.module_from_spec(SUBMISSION_SPEC)
SUBMISSION_SPEC.loader.exec_module(SUBMISSION)
ROOT = "security-continuum"
ADDRESSES = {"aws_iam_role.integration", "aws_iam_role_policy.integration"}
CONNECTION_ADDRESSES = {
    "inline": {"aws_iam_role_policy.connection[0]"},
    "managed": {"aws_iam_policy.connection[0]", "aws_iam_role_policy_attachment.connection[0]"},
}


def verify_bucket(client, selected):
    request = {"Bucket": selected["source_bucket"], "ExpectedBucketOwner": selected["account_id"]}
    client.head_bucket(**request)
    location = client.get_bucket_location(**request).get("LocationConstraint") or "us-east-1"
    versioning = client.get_bucket_versioning(**request)
    block = client.get_public_access_block(**request).get("PublicAccessBlockConfiguration") or {}
    encryption = client.get_bucket_encryption(**request).get("ServerSideEncryptionConfiguration", {}).get("Rules", [])
    if (location != selected["region"] or versioning.get("Status") != "Enabled"
            or any(block.get(key) is not True for key in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"))
            or len(encryption) != 1 or encryption[0].get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm") != "AES256"):
        raise ValueError("Continuum requires an existing private versioned SSE-S3 source bucket in the selected account and Region")


def validate(config):
    INFRA.validate_config(config)
    if set(config) != {"schema_version", "environment", "account_id", "region", "state_bucket", "role_arn", "selection"}:
        raise ValueError("Source prerequisite configuration has unexpected fields")
    selected = config["selection"]
    required = {"account_id", "region", "tenant_id", "product_id", "project_id", "connection_role_name", "source_bucket", "external_id", "source_connection_id"}
    if (not isinstance(selected, dict) or required - set(selected) or set(selected) - required - {"connection_policy_mode"}
            or selected["account_id"] != config["account_id"] or selected["region"] != config["region"]
            or any(not isinstance(value, str) or not value for value in selected.values())
            or selected.get("connection_policy_mode", "inline") not in CONNECTION_ADDRESSES
            or len(selected["external_id"]) < 32
            or not re.fullmatch(r"[A-Za-z0-9_+=,.@-]{1,64}", selected["connection_role_name"])
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", selected["source_bucket"])
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}", selected[field])
                   for field in ("tenant_id", "product_id", "project_id"))):
        raise ValueError("Source prerequisites must match one exact Product and target account")
    return selected


def review(plan, selected=None):
    changes = INFRA.review_plan(plan)
    allowed = ADDRESSES | CONNECTION_ADDRESSES[(selected or {}).get("connection_policy_mode", "inline")]
    if any(row["address"] not in allowed for row in changes):
        raise ValueError("Source prerequisite plan changes unrelated resources")
    return changes


def deploy(args):
    if getattr(args, "new_attempt_evidence", None) and (args.action != "apply-saved" or getattr(args, "rejection_evidence", None)):
        raise ValueError("A reviewed new attempt requires apply-saved and cannot combine with legacy rejection import")
    if getattr(args, "rejection_evidence", None) and args.action not in {"apply", "apply-saved"}:
        raise ValueError("Reviewed rejection import is available only during an explicitly selected apply")
    config = OPERATOR.select_operator(json.loads(args.config.read_text()), getattr(args, "active_operator", False))
    selected = validate(config)
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = config["region"]
    INFRA.LIFECYCLE.identity(config["account_id"], config["role_arn"])
    scope = sha256(json.dumps([selected[field] for field in ("tenant_id", "product_id", "project_id")], separators=(",", ":")).encode()).hexdigest()[:16]
    directory = args.receipt_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = json.loads((directory / "receipt.json").read_text()) if (directory / "receipt.json").exists() else {}
    if previous and (previous.get("account_id"), previous.get("region"), previous.get("scope")) != (config["account_id"], config["region"], scope):
        raise ValueError("Receipt directory belongs to another target")
    import boto3
    from botocore.config import Config
    verify_bucket(boto3.client("s3", region_name=config["region"]), selected)
    environment = {**os.environ, "TF_IN_AUTOMATION": "true", "TF_DATA_DIR": str(directory / ".terraform")}
    state_key = f"l5-services/{config['environment']}/{config['region']}/{ROOT}/{scope}/terraform.tfstate"
    backend = directory / "backend.json"
    backend.write_text(json.dumps({"bucket": config["state_bucket"], "key": state_key, "region": config["region"], "encrypt": True, "use_lockfile": True}))
    inputs = directory / "inputs.tfvars.json"
    inputs.write_text(json.dumps({"selection": selected}))
    def run(arguments):
        return INFRA.terraform(ROOT, arguments, directory, environment)

    run(["init", "-input=false", "-reconfigure", f"-backend-config={backend}"])
    planfile = directory / "sources.tfplan"
    if args.action == "apply-saved":
        OPERATOR.saved_receipt(directory, config, planfile)
    else:
        run(["plan", "-input=false", "-lock-timeout=60s", f"-var-file={inputs}", f"-out={planfile}"])
    changes = review(json.loads(run(["show", "-json", str(planfile)])), selected)
    receipt = {"schema_version": 1, "result": "planned", "service": "security", "scope": scope,
               "account_id": config["account_id"], "region": config["region"], "state_key": state_key,
               "changes": changes, "native_generation_started": False, "native_scan_started": False}
    if previous.get("integration_submission"):
        receipt["integration_submission"] = previous["integration_submission"]
    receipt = OPERATOR.stamp_plan(receipt, config, planfile)
    if getattr(args, "new_attempt_evidence", None):
        SUBMISSION.preview_new_attempt(config, receipt, args.new_attempt_evidence, require_review=True)
    OPERATOR.write_private(directory / "receipt.json", receipt)
    if args.action in {"apply", "apply-saved"}:
        run(["apply", "-input=false", "-lock-timeout=60s", str(planfile)])
        receipt.update(result="applied", outputs=json.loads(run(["output", "-json"])))
        OPERATOR.write_private(directory / "receipt.json", receipt)
        from l5_services.adapters.security.code_review import _pages
        provider = boto3.client("continuum", region_name=config["region"], config=Config(retries={"total_max_attempts": 1}))
        output = receipt["outputs"]
        name, role = output["integration_name"]["value"], output["integration_role_arn"]["value"]
        request = SUBMISSION.request_for(selected, name, role)
        request = SUBMISSION.retained_request(config, request, receipt.get("integration_submission"))
        inventory = list(_pages(provider.list_integrations, "items", maxResults=100))
        if getattr(args, "new_attempt_evidence", None) and inventory:
            raise ValueError("A new attempt requires freshly read complete empty native inventory")
        matches = [item for item in inventory if item.get("name") == name]
        if len(matches) > 1:
            raise ValueError("Ambiguous existing Continuum integration")
        if matches:
            integration_id = matches[0]["integrationId"]
        else:
            if getattr(args, "rejection_evidence", None):
                receipt["integration_submission"] = SUBMISSION.reviewed_rejection(
                    config, request, receipt.get("integration_submission"), args.rejection_evidence,
                    boto3.client("cloudtrail", region_name=config["region"]))
                OPERATOR.write_private(directory / "receipt.json", receipt)
            integration_id = SUBMISSION.submit(provider, config, request, receipt,
                lambda value: OPERATOR.write_private(directory / "receipt.json", value),
                new_attempt_evidence=getattr(args, "new_attempt_evidence", None), inventory=inventory)
        native = provider.get_integration(integrationId=integration_id)
        if (native.get("integrationType") != "S3" or native.get("name") != name or native.get("integrationId") != integration_id
                or native.get("integrationArn") != f"arn:aws:continuum:{config['region']}:{config['account_id']}:integrations/{integration_id}"
                or native.get("providerDetails", {}).get("s3") != {"bucket": selected["source_bucket"], "roleArn": role}):
            raise ValueError("Continuum integration identity does not match selected Product")
        receipt["integration_submission"] = {**receipt.get("integration_submission", {}),
                                             "name": name, "status": "confirmed", "integration_id": integration_id}
        receipt["continuum"] = {"source_bucket": selected["source_bucket"], "integration_ref": {
            "tenant_id": selected["tenant_id"], "project_id": selected["project_id"],
            "source_connection_id": selected["source_connection_id"], "record_type": "continuum_integration",
            "record_id": integration_id, "record_revision": native["createdAt"].isoformat()}}
        OPERATOR.write_private(directory / "receipt.json", receipt)
    print(json.dumps(receipt))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "apply", "apply-saved"])
    parser.add_argument("--active-operator", action="store_true", help="Use the current Product-account operator role; no separate OIDC role is required")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--receipt-dir", required=True, type=Path)
    parser.add_argument("--rejection-evidence", type=Path, help="Import explicitly reviewed original rejection evidence; never reset an unknown submission")
    parser.add_argument("--new-attempt-evidence", type=Path, help="Use an explicitly reviewed new token after definitive rejection; requires a saved no-op source plan")
    os.umask(0o077)
    OPERATOR.main(deploy, parser.parse_args(), "security_continuum")


if __name__ == "__main__":
    main()
