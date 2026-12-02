#!/usr/bin/env python3
"""Update an owned, installed stored-content Door; never select full Context."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CONTEXT_SCRIPTS = ROOT / "modules/agent-context/scripts"
spec = importlib.util.spec_from_file_location("retained_door_installer", CONTEXT_SCRIPTS / "deploy-worker-door.py")
door = importlib.util.module_from_spec(spec)
spec.loader.exec_module(door)


def require(test, message):
    if not test:
        raise ValueError(message)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")
    path.chmod(0o600)


def installed(state, account, environment):
    """Classify supported original ownership, using the installer's addresses."""
    require(isinstance(state, dict) and state.get("version") == 4
            and isinstance(state.get("resources"), list)
            and type(state.get("serial")) is int and state["serial"] >= 0
            and re.fullmatch(r"[a-zA-Z0-9-]{1,100}", state.get("lineage", "")),
            "Malformed original worker-door state")
    for resource in state["resources"]:
        require(isinstance(resource, dict) and isinstance(resource.get("instances"), list)
                and all(isinstance(item, dict) and isinstance(item.get("attributes"), dict)
                        for item in resource["instances"]), "Malformed original worker-door resource")
    owned = door.state_resources(state)
    if not owned:
        return False
    # A failed canonical replacement may have deleted a completed migration or
    # bootstrap Job. Their absence is resumable; every retained resource must
    # still belong to this original state. The native plan permits only these
    # Jobs to be recreated and rejects retained-resource replacement.
    require(door.ADDRESSES - door.JOBS <= set(owned),
            "Partial retained worker-door state requires canonical reconciliation")
    for address, role in door.ROLES.items():
        name = f"adp-{environment}-worker-door-{role}"
        require(owned[address].get("name") == name
                and owned[address].get("arn") == f"arn:aws:iam::{account}:role/{name}",
                "Worker Door state belongs to another target")
    bucket = owned["aws_s3_bucket.content"]
    require(bucket.get("bucket") == f"adp-{environment}-worker-door-{account}",
            "Worker Door content ownership differs")
    metadata = owned["kubernetes_namespace_v1.door"].get("metadata", [])
    require(len(metadata) == 1 and metadata[0].get("name") == "agent-context"
            and metadata[0].get("labels", {}).get("adp.dev/owner") == f"adp-{environment}-worker-door",
            "Worker Door namespace is not owned by the selected module")
    return True


def read_state(client, account, environment):
    from botocore.exceptions import ClientError
    try:
        result = client.get_object(Bucket=f"adp-terraform-state-{account}",
                                   Key=f"{environment}/modules/worker-door/terraform.tfstate",
                                   ExpectedBucketOwner=account)
    except ClientError as error:
        if error.response["Error"]["Code"] == "NoSuchKey":
            return None, None
        raise
    body = result["Body"]
    try:
        raw = body.read(4 * 1024 * 1024 + 1)
    finally:
        body.close()
    require(len(raw) <= 4 * 1024 * 1024, "Worker Door state exceeds the supported size")
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def select(*, update, scope, include, account, environment, read):
    require(not include or update and scope in {"full", "dev-box"},
            "--include-worker-door requires --update with full or --dev-box-only scope")
    if not update or scope != "full" and not include:
        return {"selected": False, "lineage": "-", "state_sha256": None}
    state, digest = read()
    present = state is not None and installed(state, account, environment)
    require(present or not include, "No installed worker Door to include; this option does not install a module")
    return {"selected": bool(present), "lineage": state["lineage"] if present else "-",
            "state_sha256": digest if present else None}


def source():
    value = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    require(re.fullmatch(r"[0-9a-f]{40}", value), "Use an immutable committed Door source")
    return value


def image(client, account, environment, revision):
    from botocore.exceptions import ClientError
    name = f"adp-{environment}-agent-context-context-mcp"
    try:
        rows = client.describe_images(registryId=account, repositoryName=name,
                                      imageIds=[{"imageTag": revision}])["imageDetails"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "ImageNotFoundException":
            return None
        raise
    require(len(rows) == 1 and revision in rows[0].get("imageTags", [])
            and re.fullmatch(r"sha256:[0-9a-f]{64}", rows[0].get("imageDigest", "")),
            "Door image lacks exact source/digest provenance")
    return rows[0]["imageDigest"]


def command(argv, work, name, environment):
    # Only fixed canonical executables and validated target/source arguments.
    # Keep potentially private Terraform/runtime output in the operation packet.
    with (work / (name + ".log")).open("x") as log:
        result = subprocess.run(argv, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
    require(result.returncode == 0, f"Worker Door {name} failed; inspect {work}")


def client(session, name):
    from botocore.config import Config
    return session.client(name, config=Config(ignore_configured_endpoint_urls=True))


def failure_details(error, args):
    """Keep concrete SDK denials without request headers, bodies or credentials."""
    from botocore.exceptions import ClientError
    result = dict(status="failed", error_type=type(error).__name__, stage=args.action,
                  account=args.account, environment=args.env, region=args.region)
    if isinstance(error, ClientError):
        operation, code = error.operation_name, error.response.get("Error", {}).get("Code", "Unknown")
        result["aws_operation"] = operation if isinstance(operation, str) and re.fullmatch(r"[A-Za-z0-9]{1,100}", operation) else "Unknown"
        result["aws_error_code"] = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code) else "Unknown"
        if operation == "GetObject":
            result.update(aws_action="s3:GetObject", resource=f"arn:aws:s3:::adp-terraform-state-{args.account}/{args.env}/modules/worker-door/terraform.tfstate")
        elif operation == "DescribeImages":
            result.update(aws_action="ecr:DescribeImages", resource=f"arn:aws:ecr:{args.region}:{args.account}:repository/adp-{args.env}-agent-context-context-mcp")
        elif operation == "GetCallerIdentity":
            result["aws_action"] = "sts:GetCallerIdentity"
    return result


def run(selection, work, session, execute=command):
    revision = source()
    require(selection["selected"] is True and selection["source"] == revision,
            "Worker Door selection differs from the current source")
    account, environment, region = (selection[key] for key in ("account", "environment", "region"))
    profile = os.environ.get("AWS_PROFILE")
    require(profile and profile == selection["profile"], "Worker Door requires the same named AWS profile")
    require(client(session, "sts").get_caller_identity()["Account"] == account, "Worker Door AWS account changed")
    state, digest = read_state(client(session, "s3"), account, environment)
    require(installed(state, account, environment) and state["lineage"] == selection["lineage"]
            and digest == selection["state_sha256"], "Original worker-door state changed before its upgrade stage")
    env = dict(os.environ, AWS_PROFILE=profile, AWS_DEFAULT_PROFILE=profile,
               AWS_REGION=region, AWS_DEFAULT_REGION=region, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true",
               STATE_BUCKET=f"adp-terraform-state-{account}", SOURCE_SHA=revision, ADP_RELEASE_BUILD="true")
    for key in list(env):
        if key.startswith(("TF_VAR_", "TF_CLI_ARGS", "AWS_ENDPOINT_URL")) or key in {
                "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_WEB_IDENTITY_TOKEN_FILE", "TF_DATA_DIR", "TF_WORKSPACE",
                "CODEBUILD_BUILDSPEC_OVERRIDE", "CODEBUILD_COMPUTE_TYPE_OVERRIDE"}:
            env.pop(key)
    # The retained builder must already be complete. Its native preview verifies
    # the platform-owned role and live resources, but this stage never applies it.
    builder = work / "builder"
    execute(["python3", str(CONTEXT_SCRIPTS / "prepare-worker-door-build.py"),
             "--account", account, "--env", environment, "--region", region,
             "--work-dir", str(builder), "--plan-only"], work, "builder-preview", env)
    plan = json.loads((builder / "worker-door-build.plan.json").read_text())
    builder_receipt = json.loads((builder / "worker-door-build-install.json").read_text())
    require(builder_receipt.get("status") == "planned" and builder_receipt.get("source_sha") == revision
            and builder_receipt.get("account_id") == account, "Canonical builder preview is incomplete")
    rows = [row for row in plan["resource_changes"] if row.get("mode", "managed") == "managed"]
    require(len(rows) == len(door.build.ADDRESSES) and {row["address"] for row in rows} == door.build.ADDRESSES
            and all(row["change"]["actions"] == ["no-op"] for row in rows),
            "Retained Door builder needs separate canonical reconciliation; no builder or IAM changes applied")
    ecr = client(session, "ecr")
    digest = image(ecr, account, environment, revision)
    if digest is None:
        # An existing immutable source tag is reused, never overwritten. The
        # canonical helper archives this commit into its own unique source key.
        execute(["bash", str(ROOT / "platform/scripts/codebuild-run.sh"),
                 f"adp-{environment}-agent-context-context-mcp-build"], work, "image-build", env)
        digest = image(ecr, account, environment, revision)
        require(digest is not None, "Completed Door build did not publish its immutable source image")
    reference = f"{account}.dkr.ecr.{region}.amazonaws.com/adp-{environment}-agent-context-context-mcp@{digest}"
    save(work / "image.json", {"source": revision, "image": reference})
    # A build can take time. Recheck the original binding before the native
    # installer discovers and plans it, rather than silently adopting a new state.
    state, current_digest = read_state(client(session, "s3"), account, environment)
    require(current_digest == selection["state_sha256"] and installed(state, account, environment),
            "Original worker-door state changed during image preparation")
    execute(["python3", str(CONTEXT_SCRIPTS / "deploy-worker-door.py"),
             "--account", account, "--env", environment, "--region", region,
             "--image", reference, "--work-dir", str(work / "deployment"),
             "--require-no-iam-changes"], work, "deploy", env)
    receipt = json.loads((work / "deployment/worker-door-install.json").read_text())
    require(receipt.get("status") == "ready" and receipt.get("source_sha") == revision
            and receipt.get("account_id") == account
            and receipt.get("stages", {}).get("apply", {}).get("status") == "passed"
            and receipt["stages"]["apply"].get("state_lineage") == selection["lineage"],
            "Canonical Door migration/rollout verification is incomplete")
    save(work / "result.json", {"status": "ready", "source": revision, "image": reference,
                              "account": account, "original_lineage": selection["lineage"],
                              "native_receipt": str(work / "deployment/worker-door-install.json")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "run"))
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--scope", choices=("full", "dev-box", "other"), default="other")
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--include", action="store_true")
    parser.add_argument("--selection", type=Path, required=True)
    args = parser.parse_args()
    work = None
    try:
        os.umask(0o077)
        require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.env)
                and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", args.region), "Invalid worker Door target")
        import boto3
        session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE") or None, region_name=args.region)
        if args.action == "select":
            selected = select(update=args.update, scope=args.scope, include=args.include,
                              account=args.account, environment=args.env,
                              read=lambda: read_state(client(session, "s3"), args.account, args.env))
            require(not selected["selected"] or os.environ.get("AWS_PROFILE"),
                    "Select the confirmed Door account with --aws-profile before updating")
            selected.update(account=args.account, environment=args.env, region=args.region,
                            profile=os.environ.get("AWS_PROFILE"), source=source())
            save(args.selection, selected)
            print(("on" if selected["selected"] else "off") + ":" + selected["lineage"])
        else:
            selected = json.loads(args.selection.read_text())
            require(all(selected[key] == value for key, value in
                        (("account", args.account), ("environment", args.env), ("region", args.region))),
                    "Worker Door selection target changed")
            work = Path(tempfile.mkdtemp(prefix="adp-worker-door-upgrade-"))
            print(f"Worker Door upgrade evidence: {work}", flush=True)
            run(selected, work, session)
    except Exception as error:
        # AWS/SDK exceptions may carry credentials or request payloads. The
        # canonical module logs remain private; print only safe classifications.
        message = str(error) if isinstance(error, ValueError) else type(error).__name__
        failure_path = (work if work else args.selection.parent) / "failure.json"
        try:
            details = failure_details(error, args)
            save(failure_path, details)
            if "aws_operation" in details:
                message = f"{details['aws_operation']} {details['aws_error_code']}"
            print(f"Worker Door failure evidence: {failure_path}", flush=True)
        except (OSError, ImportError):
            pass
        parser.exit(1, f"Worker Door upgrade stopped: {message}\n")


if __name__ == "__main__":
    main()
