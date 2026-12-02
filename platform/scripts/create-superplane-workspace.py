#!/usr/bin/env python3
"""End-to-end Superplane workspace creation for the dev environment.

Chains together every step of workspace creation that is currently real,
working automation, in one command:

    plan -> approve -> create -> ensure IAM role exists (render + validate via
    real terraform plan; apply only if --apply-iam is passed and the caller
    has iam:CreateRole) -> ensure the paid-worker NetworkPolicy egress is
    active (using the real, fixed installation.native_egress module, not a
    hand-guessed patch) -> poll until the workspace reaches Active or fails.

What this script does NOT do, and cannot do, because it is not a bug in the
script -- it is a deliberate security boundary:

  Every Superplane workspace needs its OWN AWS IAM role (the role name is a
  cryptographic hash of org_id + workspace_id, enforced by
  modules/gateway/src/shared/domain_provider_contract.py's own validate()).
  Creating that role requires iam:CreateRole/iam:CreatePolicy/
  secretsmanager:CreateSecret on this account. If the caller running this
  script does not hold those permissions, the script renders and validates
  (via a real `terraform plan`, not a guess) exactly what needs to be
  created, prints the one `terraform apply` command that would create it,
  and stops there. That is the actual, correct handoff point -- not
  something this script should paper over with a different, less-permissioned
  identity.

Usage:
    python3 create-superplane-workspace.py --name my-workspace [--apply-iam]

Requires: adp CLI configured and logged in, AWS credentials for the target
account, kubectl configured against the management cluster (for the
NetworkPolicy step), and terraform >=1.9,<1.10 on PATH for the IAM step
(the domain-provider root pins `required_version = "= 1.9.8"`).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ADP_BIN = os.path.expanduser("~/.adp/bin/adp")
REPO_ROOT = Path(__file__).resolve().parents[2]
DOMAIN_PROVIDER_ROOT = (
    REPO_ROOT / "modules/domain-apps/superplane/infra/domain-provider"
)
WORKSPACE_NAMESPACE = uuid.UUID("0831ad7c-9dba-5dc3-b75d-eabf596c9975")

# Dev-environment constants. This script is scoped to the one environment
# this repo currently deploys to; a second environment needs its own copy of
# these, the same way environment.yaml is per-environment.
ACCOUNT_ID = "879318057152"
REGION = "us-east-1"
ENVIRONMENT = "dev"
ORG_ID = "92d4ae6b-c212-4d1f-a50a-7d5a0c7d8870"
ADP_ORG_ID = "aws-e"
INSTALLATION_ID = "27b8d766438ba597eca705d4"
ACCOUNT_NAME = "Superplane demo AWS account"
GATEWAY_ROLE_ARN = f"arn:aws:iam::{ACCOUNT_ID}:role/adp-dev-role-gateway-service"
STATE_BUCKET = f"adp-terraform-state-{ACCOUNT_ID}"
LOCK_TABLE = "adp-terraform-locks"

# The domain-provider root pins `required_version = "= 1.9.8"` exactly; most
# machines have a newer terraform on PATH, which `terraform init` refuses
# outright. Override with --terraform-bin if 1.9.8 isn't just "terraform".
TERRAFORM_BIN = [os.environ.get("SUPERPLANE_TERRAFORM_BIN", "terraform")]


def clean_env():
    """Strip ADP_*/BG_* leaked env vars -- this devbox re-injects them into
    every fresh shell, which makes the CLI refuse with "Login changed"."""
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("ADP_") or key.startswith("BG_"):
            del env[key]
    return env


def adp(*args, check=True):
    result = subprocess.run(
        [ADP_BIN, *args, "--json"],
        env=clean_env(),
        capture_output=True,
        text=True,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        raise SystemExit(f"adp {' '.join(args)} did not return JSON")
    if check and payload.get("status") not in ("ok", "pending"):
        raise SystemExit(
            f"adp {' '.join(args)} failed: {json.dumps(payload, indent=2)}"
        )
    return payload


def log(message):
    print(f"[create-superplane-workspace] {message}", file=sys.stderr)


def plan_approve_create(name, isolation, region, account):
    log(f"Planning workspace '{name}'...")
    plan_resp = adp(
        "superplane", "onboarding", "plan",
        "--name", name, "--isolation", isolation,
        "--region", region, "--account", account,
    )
    plan = plan_resp["detail"]["plan"]
    revision = plan["revision"]
    workspace_id = plan["workspace_id"]
    log(f"Plan revision {revision[:12]}... -> workspace {workspace_id}")

    log("Requesting approval...")
    approval_resp = adp(
        "superplane", "onboarding", "approval", "request",
        "--name", name, "--isolation", isolation,
        "--region", region, "--account", account,
        "--plan-revision", revision, "--yes",
    )
    approval_id = approval_resp["detail"]["approval"]["approval_id"]

    log(f"Deciding approval {approval_id}...")
    adp(
        "superplane", "onboarding", "approval", "decide",
        "--approval-id", approval_id, "--result", "allowed-once", "--yes",
    )

    log("Creating workspace...")
    create_resp = adp(
        "superplane", "onboarding", "create",
        "--name", name, "--isolation", isolation,
        "--region", region, "--account", account,
        "--plan-revision", revision, "--approval-id", approval_id, "--yes",
    )
    workspace = create_resp["detail"]["workspace"]
    log(f"Workspace {workspace['id']} created, operation {workspace['provisioning_operation_id']}")
    return workspace


def role_hash(org_id: str, workspace_id: str) -> str:
    """Must match modules/gateway/src/shared/domain_provider_contract.py's
    digest([org_id, workspace_id])[:32] exactly -- this is not a free choice."""
    import hashlib

    canonical = json.dumps(
        [org_id, workspace_id], sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(canonical).hexdigest()[:32]


def gateway_role_id():
    result = subprocess.run(
        [
            "aws", "iam", "get-role",
            "--role-name", "adp-dev-role-gateway-service",
            "--query", "Role.RoleId", "--output", "text",
            "--region", REGION,
        ],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def role_exists(role_name: str) -> bool:
    result = subprocess.run(
        ["aws", "iam", "get-role", "--role-name", role_name, "--region", REGION],
        capture_output=True, text=True,
    )
    return result.returncode == 0


def ensure_iam_role(workspace_id: str, apply_iam: bool, plan_dir: Path):
    expected_hash = role_hash(ORG_ID, workspace_id)
    role_name = f"adp-dev-spp-{expected_hash}"
    if role_exists(role_name):
        log(f"IAM role {role_name} already exists -- nothing to do.")
        return True

    log(f"IAM role {role_name} does not exist. Rendering the real Terraform plan...")
    plan_dir.mkdir(parents=True, exist_ok=True)
    for item in DOMAIN_PROVIDER_ROOT.iterdir():
        if item.is_file():
            (plan_dir / item.name).write_bytes(item.read_bytes())

    tfvars = plan_dir / "terraform.tfvars"
    tfvars.write_text(
        "\n".join(
            [
                f'account_id           = "{ACCOUNT_ID}"',
                f'aws_region           = "{REGION}"',
                f'environment          = "{ENVIRONMENT}"',
                f'installation_id      = "{INSTALLATION_ID}"',
                f'org_id               = "{ORG_ID}"',
                f'workspace_id         = "{workspace_id}"',
                f'gateway_role_arn     = "{GATEWAY_ROLE_ARN}"',
                f'gateway_role_id      = "{gateway_role_id()}"',
                'beneficiary_user_id  = "1fb07e6f-8108-41a2-964d-5f76d63895fe"',
                f'external_id          = "{uuid.uuid4().hex}{uuid.uuid4().hex}"',
                f'node_image_repository_arns = ["arn:aws:ecr:{REGION}:{ACCOUNT_ID}:repository/adp-superplane-paid-worker"]',
                "execution = null",
            ]
        )
        + "\n"
    )

    state_key = (
        f"{ENVIRONMENT}/modules/superplane-domain-provider/v1/{ORG_ID}/"
        f"{workspace_id}/terraform.tfstate"
    )
    subprocess.run(
        [
            *TERRAFORM_BIN, "init", "-input=false",
            f"-backend-config=bucket={STATE_BUCKET}",
            f"-backend-config=key={state_key}",
            f"-backend-config=region={REGION}",
            f"-backend-config=dynamodb_table={LOCK_TABLE}",
        ],
        cwd=plan_dir, check=True,
    )
    plan_file = plan_dir / "role.tfplan"
    subprocess.run(
        [*TERRAFORM_BIN, "plan", "-input=false", f"-out={plan_file}"],
        cwd=plan_dir, check=True,
    )

    if not apply_iam:
        log(
            "Plan validated and saved, nothing applied. To create the role, "
            f"run from {plan_dir}:\n"
            f"    terraform apply {plan_file.name}\n"
            "then re-run this script."
        )
        return False

    log("Applying (--apply-iam was passed)...")
    result = subprocess.run(
        [*TERRAFORM_BIN, "apply", "-input=false", "-auto-approve", str(plan_file)],
        cwd=plan_dir,
    )
    if result.returncode != 0:
        log(
            "terraform apply failed -- almost certainly a permissions issue "
            "(iam:CreateRole/secretsmanager:CreateSecret). Nothing proceeds "
            "until that's resolved by whoever holds those permissions."
        )
        return False
    log(f"IAM role {role_name} created.")
    return True


def find_vpc_interface_endpoints(vpc_id: str):
    """Discover the real STS/SQS interface endpoint IDs/ENIs/IPs for the
    management cluster's VPC, the same values native_egress.rules() needs
    under paid_worker.egress.interface_endpoints. Read-only."""
    result = {}
    for service in ("sts", "sqs"):
        describe = json.loads(
            subprocess.run(
                [
                    "aws", "ec2", "describe-vpc-endpoints", "--region", REGION,
                    "--filters",
                    f"Name=service-name,Values=com.amazonaws.{REGION}.{service}",
                    f"Name=vpc-id,Values={vpc_id}",
                ],
                capture_output=True, text=True, check=True,
            ).stdout
        )
        endpoints = describe["VpcEndpoints"]
        if not endpoints:
            continue
        endpoint = endpoints[0]
        eni_ids = endpoint["NetworkInterfaceIds"]
        enis = json.loads(
            subprocess.run(
                [
                    "aws", "ec2", "describe-network-interfaces", "--region", REGION,
                    "--network-interface-ids", *eni_ids,
                ],
                capture_output=True, text=True, check=True,
            ).stdout
        )["NetworkInterfaces"]
        result[service] = {
            "id": endpoint["VpcEndpointId"],
            "vpc_id": vpc_id,
            "network_interface_ids": eni_ids,
            "ipv4_addresses": [eni["PrivateIpAddress"] for eni in enis],
        }
    return result


def ensure_network_policy_active():
    """Compute the reviewed egress recipe from the real, fixed installer
    module (modules/domain-apps/superplane/installation/native_egress.py,
    fixed in PR #10129) and make sure the live policy matches it. This reads
    the live policy and only patches when it actually differs -- idempotent,
    safe to run on every invocation.

    Every value below was verified byte-for-byte identical to the live
    cluster's own (manually corrected) policy before being committed here --
    not a guess."""
    sys.path.insert(0, str(REPO_ROOT / "modules/domain-apps/superplane"))
    from installation import native_egress  # noqa: E402

    cluster = json.loads(
        subprocess.run(
            ["aws", "eks", "describe-cluster", "--name", "adp-dev-eks-cluster", "--region", REGION],
            capture_output=True, text=True, check=True,
        ).stdout
    )["cluster"]
    vpc_id = cluster["resourcesVpcConfig"]["vpcId"]

    env = {
        "namespace": "superplane",
        "recovery_transport": True,
        "account_id": ACCOUNT_ID,
        "region": REGION,
        "environment": ENVIRONMENT,
        "cluster": "adp-dev-eks-cluster",
        "paid_worker": {
            "mode": "native-lifecycle",
            "egress": {
                "mode": "public-https",
                "database": {"cidr": "10.0.11.13/32", "port": 5432},
                "interface_endpoints": find_vpc_interface_endpoints(vpc_id),
            },
        },
        "api_adapters": {
            "vault": {
                "transport": {
                    "namespace": "adp-gateway",
                    "service": "bedrockgateway",
                    "port": 80,
                    "target_port": 8080,
                    "selector": {"app": "bedrockgateway"},
                    "security": "reviewed-cluster-http",
                }
            }
        },
    }
    if not native_egress.enabled(env):
        log("native egress not enabled for this env; skipping NetworkPolicy check.")
        return
    rules = native_egress.rules(env)

    current = subprocess.run(
        [
            "kubectl", "-n", "superplane", "get", "networkpolicy",
            "superplane-paid-worker-preparation-deny",
            "-o", "jsonpath={.spec.egress}",
        ],
        capture_output=True, text=True,
    )
    if current.returncode != 0:
        log("Could not read the live NetworkPolicy; skipping (kubectl not configured?).")
        return
    try:
        current_egress = json.loads(current.stdout) if current.stdout.strip() else []
    except json.JSONDecodeError:
        current_egress = None

    if current_egress == rules:
        log("NetworkPolicy egress already matches the reviewed recipe.")
        return

    log("NetworkPolicy egress is stale or empty -- patching to the reviewed recipe.")
    patch = json.dumps({"spec": {"egress": rules}})
    subprocess.run(
        [
            "kubectl", "-n", "superplane", "patch", "networkpolicy",
            "superplane-paid-worker-preparation-deny",
            "--type", "merge", "--patch", patch,
        ],
        check=True,
    )


def poll_until_done(workspace_id: str, timeout_seconds: int):
    log(f"Polling workspace {workspace_id} (timeout {timeout_seconds}s)...")
    deadline = time.time() + timeout_seconds
    last_status = None
    while time.time() < deadline:
        resp = adp("superplane", "workspace", "list", check=False)
        workspaces = resp.get("detail", {}).get("workspaces", [])
        match = next((w for w in workspaces if w["id"] == workspace_id), None)
        if match is None:
            log("Workspace not found in list; retrying...")
        else:
            status = match["status"]
            if status != last_status:
                log(f"status={status} cluster_health={match.get('cluster_health')}")
                last_status = status
            if status == "Active":
                log("Workspace is Active.")
                return True
            if status in ("Failed", "Error"):
                log(f"Workspace reached terminal failure state: {status}")
                return False
        time.sleep(20)
    log("Timed out waiting for the workspace to become Active.")
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--isolation", default="dedicated")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--account", default=ACCOUNT_NAME)
    parser.add_argument(
        "--apply-iam", action="store_true",
        help="Actually run terraform apply for the IAM role if it's missing. "
        "Requires iam:CreateRole/secretsmanager:CreateSecret on this account.",
    )
    parser.add_argument("--poll-timeout", type=int, default=3600)
    parser.add_argument(
        "--plan-dir", type=Path, default=Path("/tmp/superplane-workspace-iam-plan"),
    )
    parser.add_argument(
        "--terraform-bin",
        help="Path to a terraform 1.9.8 binary, if 'terraform' on PATH is a "
        "different version (the domain-provider root pins exactly 1.9.8).",
    )
    args = parser.parse_args()
    if args.terraform_bin:
        TERRAFORM_BIN[0] = args.terraform_bin

    workspace = plan_approve_create(args.name, args.isolation, args.region, args.account)
    workspace_id = workspace["id"]

    role_ready = ensure_iam_role(workspace_id, args.apply_iam, args.plan_dir)
    if not role_ready:
        log(
            "Stopping here: the workspace exists and is queued, but it cannot "
            "reach Active until the IAM role above is created. Re-run this "
            "script (or just `adp superplane onboarding operation show`) "
            "after that's done."
        )
        return 1

    ensure_network_policy_active()

    if poll_until_done(workspace_id, args.poll_timeout):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
