#!/usr/bin/env python3
"""Install only the reviewed Well-Architected source prerequisites under operator authority."""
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
ROOT = "well-architected-sources"
ADDRESSES = {"aws_iam_role.source_reader", "aws_iam_role_policy.source_reader", "aws_iam_role_policy.connection"}


def validate(config):
    INFRA.validate_config(config)
    if set(config) != {"schema_version", "environment", "account_id", "region", "state_bucket", "role_arn", "selection"}:
        raise ValueError("Source prerequisite configuration has unexpected fields")
    selected = config["selection"]
    if (not isinstance(selected, dict) or set(selected) != {
            "account_id", "region", "tenant_id", "product_id", "project_id", "connection_role_name", "source_bucket"}
            or selected["account_id"] != config["account_id"] or selected["region"] != config["region"]
            or any(not isinstance(value, str) or not value for value in selected.values())
            or not re.fullmatch(r"[A-Za-z0-9_+=,.@-]{1,64}", selected["connection_role_name"])
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", selected["source_bucket"])
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}", selected[field])
                   for field in ("tenant_id", "product_id", "project_id"))):
        raise ValueError("Source prerequisites must match one exact Product and target account")
    return selected


def review(plan):
    changes = INFRA.review_plan(plan)
    if any(row["address"] not in ADDRESSES for row in changes):
        raise ValueError("Source prerequisite plan changes unrelated resources")
    return changes


def deploy(args):
    config = OPERATOR.select_operator(json.loads(args.config.read_text()), getattr(args, "active_operator", False))
    selected = validate(config)
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = config["region"]
    INFRA.LIFECYCLE.identity(config["account_id"], config["role_arn"])
    scope = sha256(json.dumps([selected[field] for field in ("tenant_id", "product_id", "project_id")], separators=(",", ":")).encode()).hexdigest()[:16]
    directory = args.receipt_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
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
    changes = review(json.loads(run(["show", "-json", str(planfile)])))
    receipt = {"schema_version": 1, "result": "planned", "service": "well_architected", "scope": scope,
               "account_id": config["account_id"], "region": config["region"], "state_key": state_key,
               "changes": changes, "native_generation_started": False, "support_enrolled": False}
    receipt = OPERATOR.stamp_plan(receipt, config, planfile)
    OPERATOR.write_private(directory / "receipt.json", receipt)
    if args.action in {"apply", "apply-saved"}:
        run(["apply", "-input=false", "-lock-timeout=60s", str(planfile)])
        receipt.update(result="applied", outputs=json.loads(run(["output", "-json"])))
        OPERATOR.write_private(directory / "receipt.json", receipt)
    print(json.dumps(receipt))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "apply", "apply-saved"])
    parser.add_argument("--active-operator", action="store_true", help="Use the current Product-account operator role; no separate OIDC role is required")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--receipt-dir", required=True, type=Path)
    os.umask(0o077)
    OPERATOR.main(deploy, parser.parse_args(), "well_architected")


if __name__ == "__main__":
    main()
