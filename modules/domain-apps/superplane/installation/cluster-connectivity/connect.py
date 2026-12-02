#!/usr/bin/env python3
"""Repeatable, operator-run private EKS connectivity. No saved AWS credentials."""

import argparse
import configparser
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
TERRAFORM = HERE.parents[1] / "infra" / "cluster-connectivity"
ACCOUNT = re.compile(r"[0-9]{12}")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}")


class Refused(Exception):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private_write(path, content):
    if path.is_symlink():
        raise Refused("Refusing a symlink output")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def write_json(path, value):
    private_write(path, json.dumps(value, indent=2) + "\n")


def run(command, *, env=None, capture=True):
    result = subprocess.run(
        command, env=env, text=True, capture_output=capture, check=False
    )
    if result.returncode:
        # AWS/CLI errors can contain tokens, signed URLs, or private role details.
        match = re.search(
            r"An error occurred \(([A-Za-z0-9_.]+)\)", result.stderr or ""
        )
        reason = match.group(1) if match else f"exit {result.returncode}"
        raise Refused(
            f"{Path(command[0]).name} command failed ({reason}); inspect the private tool output or run that check with your operator profile"
        )
    return result.stdout if capture else ""


def load_config(path):
    c = json.loads(path.read_text())
    allowed = {"name", "region", "adp", "target", "state", "accept_ram_invitation"}
    if set(c) - allowed or not re.fullmatch(r"[a-z][a-z0-9-]{2,39}", c.get("name", "")):
        raise Refused("Invalid connection name or unknown configuration field")
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", c.get("region", "")):
        raise Refused("Supply one commercial AWS region for both clusters")
    for side in ("adp", "target"):
        x = c[side]
        if not ACCOUNT.fullmatch(x.get("account_id", "")) or not NAME.fullmatch(
            x.get("cluster", "")
        ):
            raise Refused("Each cluster requires its expected account ID and name")
        keys = {"account_id", "cluster", "profile", "subnet_ids"}
        keys |= (
            {"source_security_group_ids", "role_arn", "operator_principal_arn"}
            if side == "adp"
            else {"connection_id", "product_id", "project_id"}
        )
        if set(x) - keys:
            raise Refused(
                "Unknown cluster configuration field; credentials are not configuration inputs"
            )
        if side == "target" and x.get("connection_id"):
            if x.get("profile") or not x.get("product_id"):
                raise Refused("Use a Product connection ID or an AWS profile, not both")
            if not all(
                NAME.fullmatch(x[k]) for k in ("connection_id", "product_id") if k in x
            ):
                raise Refused("Invalid connection reference")
        elif not x.get("profile"):
            raise Refused("Provide an explicit operator AWS profile")
    if not c["adp"].get("source_security_group_ids"):
        raise Refused("Specify the actual ADP API/worker source security groups")
    if type(c.get("accept_ram_invitation", True)) is not bool:
        raise Refused("accept_ram_invitation must be boolean")
    s = c["state"]
    if set(s) - {
        "bucket",
        "region",
        "prefix",
        "account_id",
        "profile",
    } or not ACCOUNT.fullmatch(s.get("account_id", "")):
        raise Refused(
            "Specify the existing state bucket, owner account, region and operator profile"
        )
    if not all(s.get(k) for k in ("bucket", "region", "profile")):
        raise Refused("Incomplete state backend configuration")
    return c


def clean_aws_env():
    env = dict(os.environ)
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    ):
        env.pop(key, None)
    env["AWS_PAGER"] = ""
    return env


class Connection:
    def __init__(self, config, workdir):
        self.c = config
        self.root = workdir.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.env = clean_aws_env()
        self.target_env = dict(self.env)
        self.target_profile = config["target"].get("profile")
        self.target_config = None
        if config["target"].get("connection_id"):
            target = config["target"]
            executable = shutil.which("adp")
            if executable is None:
                raise Refused(
                    "Install/sign in to the ADP CLI to use a saved AWS connection"
                )
            command = [
                executable,
                "aws",
                "session",
                target["connection_id"],
                "--product",
                target["product_id"],
                "--credential-process",
            ]
            if target.get("project_id"):
                command += ["--project", target["project_id"]]
            self.target_profile = "superplane-target"
            self.target_config = self.root / "target-aws.config"
            p = configparser.RawConfigParser()
            p["profile superplane-target"] = {
                "region": config["region"],
                "credential_process": shlex.join(command),
            }
            import io

            output = io.StringIO()
            p.write(output)
            private_write(self.target_config, output.getvalue())
            self.target_env["AWS_CONFIG_FILE"] = str(self.target_config)

    def aws(self, side, *args):
        profile = self.target_profile if side == "target" else self.c[side]["profile"]
        env = self.target_env if side == "target" else self.env
        region = self.c["state"]["region"] if side == "state" else self.c["region"]
        return json.loads(
            run(
                [
                    "aws",
                    "--profile",
                    profile,
                    "--region",
                    region,
                    "--output",
                    "json",
                    *args,
                ],
                env=env,
            )
        )

    def verify_state_bucket(self):
        # Terraform's S3 backend does not support expected_bucket_owner.
        # Check ownership with S3 before init and again before a saved apply.
        state = self.c["state"]
        run(
            [
                "aws",
                "--profile",
                state["profile"],
                "--region",
                state["region"],
                "s3api",
                "head-bucket",
                "--bucket",
                state["bucket"],
                "--expected-bucket-owner",
                state["account_id"],
            ],
            env=self.env,
        )

    def discover(self):
        result = {}
        for side in ("adp", "target"):
            spec = self.c[side]
            identity = self.aws(side, "sts", "get-caller-identity")
            if identity["Account"] != spec["account_id"]:
                raise Refused(f"{side} AWS profile resolves to the wrong account")
            cluster = self.aws(
                side, "eks", "describe-cluster", "--name", spec["cluster"]
            )["cluster"]
            if cluster["status"] != "ACTIVE" or cluster["arn"].split(":")[3:5] != [
                self.c["region"],
                spec["account_id"],
            ]:
                raise Refused(
                    "Cluster identity/region/status differs from configuration"
                )
            if (
                side == "target"
                and not cluster["resourcesVpcConfig"]["endpointPrivateAccess"]
            ):
                raise Refused("Target private EKS endpoint must already be enabled")
            vpc = cluster["resourcesVpcConfig"]["vpcId"]
            subnets = self.aws(
                side,
                "ec2",
                "describe-subnets",
                "--filters",
                f"Name=vpc-id,Values={vpc}",
            )["Subnets"]
            chosen = select_subnets(subnets, spec.get("subnet_ids"))
            for attribute in ("enableDnsSupport", "enableDnsHostnames"):
                reply = self.aws(
                    side,
                    "ec2",
                    "describe-vpc-attribute",
                    "--vpc-id",
                    vpc,
                    "--attribute",
                    attribute,
                )
                if not reply[attribute[0].upper() + attribute[1:]]["Value"]:
                    raise Refused(f"{side} VPC must enable {attribute}")
            result[side] = {
                "arn": cluster["arn"],
                "vpc_id": vpc,
                "subnet_ids": chosen,
                "endpoint": cluster["endpoint"],
            }
        if result["adp"]["arn"] == result["target"]["arn"]:
            raise Refused("Choose different clusters")
        state = self.aws("state", "sts", "get-caller-identity")
        if state["Account"] != self.c["state"]["account_id"]:
            raise Refused("State operator belongs to the wrong account")
        self.verify_state_bucket()
        write_json(self.root / "discovery.json", result)
        return result

    def stage(self, bootstrap=False):
        found = self.discover()
        directory = self.root / ("bootstrap" if bootstrap else "connection")
        directory.mkdir(exist_ok=True, mode=0o700)
        source = TERRAFORM / "bootstrap-adp" if bootstrap else TERRAFORM
        for path in source.glob("*.tf"):
            private_write(directory / path.name, path.read_text())
        lock = source / ".terraform.lock.hcl"
        if lock.exists():
            private_write(directory / lock.name, lock.read_text())
        values = {
            "connection_name": self.c["name"],
            "region": self.c["region"],
            "adp_account_id": self.c["adp"]["account_id"],
            "adp_profile": self.c["adp"]["profile"],
            "target_account_id": self.c["target"]["account_id"],
        }
        if bootstrap:
            principal = self.c["adp"].get("operator_principal_arn", "")
            if not re.fullmatch(
                r"arn:aws:iam::"
                + self.c["adp"]["account_id"]
                + r":role/[A-Za-z0-9+=,.@_/-]+",
                principal,
            ):
                raise Refused(
                    "Bootstrap requires the exact existing ADP operator IAM role ARN"
                )
            values.update(
                operator_principal_arn=principal,
                adp_vpc_id=found["adp"]["vpc_id"],
                adp_subnet_ids=found["adp"]["subnet_ids"],
                adp_cluster_name=self.c["adp"]["cluster"],
            )
        else:
            values.update(
                target_profile=self.target_profile,
                target_config_file=str(self.target_config)
                if self.target_config
                else None,
                adp_role_arn=self.c["adp"].get("role_arn"),
                adp_cluster_name=self.c["adp"]["cluster"],
                target_cluster_name=self.c["target"]["cluster"],
                adp_subnet_ids=found["adp"]["subnet_ids"],
                target_subnet_ids=found["target"]["subnet_ids"],
                adp_source_security_group_ids=self.c["adp"][
                    "source_security_group_ids"
                ],
                accept_ram_invitation=self.c.get("accept_ram_invitation", True),
            )
        write_json(directory / "inputs.tfvars.json", values)
        state = self.c["state"]
        pair = digest([found["adp"]["arn"], found["target"]["arn"]])[:24]
        backend = {
            "bucket": state["bucket"],
            "key": f"{state.get('prefix', 'superplane').strip('/')}/cluster-connectivity/{pair}/{directory.name}.tfstate",
            "region": state["region"],
            "profile": state["profile"],
            "allowed_account_ids": [state["account_id"]],
            "encrypt": True,
            "use_lockfile": True,
        }
        write_json(directory / "backend.json", backend)
        self.tf(
            directory,
            "init",
            "-input=false",
            "-reconfigure",
            "-backend-config=backend.json",
        )
        return directory

    def tf(self, directory, *args, capture=False):
        return run(
            ["terraform", f"-chdir={directory}", *args], env=self.env, capture=capture
        )

    def plan(self, bootstrap=False):
        d = self.stage(bootstrap)
        self.tf(
            d,
            "plan",
            "-input=false",
            "-lock-timeout=60s",
            "-var-file=inputs.tfvars.json",
            "-out=reviewed.tfplan",
        )
        plan = json.loads(self.tf(d, "show", "-json", "reviewed.tfplan", capture=True))
        assert_plan(plan)
        write_json(
            d / "plan-receipt.json",
            {
                "config": digest(self.c),
                "discovery": digest(
                    json.loads((self.root / "discovery.json").read_text())
                ),
                "files": source_digest(d),
                "plan": hashlib.sha256(
                    (d / "reviewed.tfplan").read_bytes()
                ).hexdigest(),
            },
        )
        print(
            "Plan saved. Review the Terraform changes before the corresponding apply command."
        )

    def apply(self, bootstrap=False):
        d = self.root / ("bootstrap" if bootstrap else "connection")
        receipt = json.loads((d / "plan-receipt.json").read_text())
        if receipt != {
            "config": digest(self.c),
            "discovery": receipt.get("discovery"),
            "files": source_digest(d),
            "plan": hashlib.sha256((d / "reviewed.tfplan").read_bytes()).hexdigest(),
        }:
            raise Refused("Configuration or plan changed; create and review a new plan")
        if digest(self.discover()) != receipt.get("discovery"):
            raise Refused(
                "Cluster endpoint or topology changed after planning; create a new plan"
            )
        self.tf(d, "apply", "-input=false", "-lock-timeout=60s", "reviewed.tfplan")
        output = json.loads(self.tf(d, "output", "-json", capture=True))
        write_json(d / "outputs.json", output)
        if bootstrap:
            print(
                "ADP setup role created. Put the role_arn output in adp.role_arn, then plan the connection."
            )
        else:
            print(
                "Connection resources applied. Run verify from each actual ADP caller; registration is still separate."
            )

    def verify(self, args):
        self.discover()
        d = self.root / "connection"
        output = json.loads(self.tf(d, "output", "-json", capture=True))["connection"][
            "value"
        ]
        context = json.loads(
            run(
                [
                    "kubectl",
                    "--context",
                    args.context,
                    "config",
                    "view",
                    "--minify",
                    "-o",
                    "json",
                ]
            )
        )
        found = json.loads((self.root / "discovery.json").read_text())
        if (
            context["clusters"][0]["cluster"]["server"] != found["adp"]["endpoint"]
            or output["adp_cluster_arn"] != found["adp"]["arn"]
            or output["target_cluster_arn"] != found["target"]["arn"]
            or output["target_endpoint"] != found["target"]["endpoint"]
        ):
            raise Refused(
                "Probe context or Terraform output does not match the configured clusters"
            )
        interfaces = self.aws(
            "adp",
            "ec2",
            "describe-network-interfaces",
            "--network-interface-ids",
            *output["endpoint_eni_ids"],
        )["NetworkInterfaces"]
        expected_ips = [i["PrivateIpAddress"] for i in interfaces]
        if not expected_ips:
            raise Refused("No endpoint IPs available")
        config = {
            **output,
            "expected_ips": expected_ips,
            "target_namespace": args.target_namespace,
            "runtime_role_arn": args.runtime_role_arn,
            "node": args.node,
            "target_pod": args.target_pod,
            "target_container": args.target_container,
        }
        script = "CONFIG = " + repr(config) + "\n" + (HERE / "probe.py").read_text()
        command = [
            "kubectl",
            "--context",
            args.context,
            "-n",
            args.namespace,
            "exec",
            "-i",
            args.pod,
        ]
        if args.container:
            command += ["-c", args.container]
        command += ["--", "python3", "-"]
        result = subprocess.run(
            command, input=script, text=True, capture_output=True, check=False
        )
        # Probe emits only fixed stages, no tokens, kubeconfigs or workload log text.
        if result.returncode:
            raise Refused("In-pod probe failed: " + result.stdout.strip()[:1000])
        report = json.loads(result.stdout)
        write_json(
            self.root / "verification.json",
            {
                "caller": {
                    "context": args.context,
                    "namespace": args.namespace,
                    "pod": args.pod,
                    "container": args.container,
                },
                "result": report,
            },
        )
        print(json.dumps(report, indent=2))


def select_subnets(subnets, selected=None):
    allowed = {s["SubnetId"]: s for s in subnets}
    if selected and (
        len(set(selected)) != len(selected) or set(selected) - set(allowed)
    ):
        raise Refused("Selected subnets are duplicated or outside the cluster VPC")
    candidates = (
        [allowed[s] for s in selected]
        if selected
        else sorted(subnets, key=lambda s: s["SubnetId"])
    )
    by_zone = {}
    for s in candidates:
        usable = (
            not s["MapPublicIpOnLaunch"]
            and s.get("AvailableIpAddressCount", 0) >= 16
            and s["State"] == "available"
        )
        if selected and (not usable or s["AvailabilityZoneId"] in by_zone):
            raise Refused(
                "Selected subnets need free IPs, no auto-public IP assignment and distinct AZs"
            )
        if usable:
            by_zone.setdefault(s["AvailabilityZoneId"], s["SubnetId"])
    if not by_zone:
        raise Refused("No eligible subnets; provide suitable existing subnets")
    return sorted(by_zone.values())


def source_digest(directory):
    paths = [
        *directory.glob("*.tf"),
        directory / "inputs.tfvars.json",
        directory / "backend.json",
        directory / ".terraform.lock.hcl",
    ]
    return digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})


def assert_plan(plan):
    allowed = {
        "terraform_data",
        "aws_security_group",
        "aws_vpc_security_group_ingress_rule",
        "aws_vpc_security_group_egress_rule",
        "aws_vpclattice_resource_gateway",
        "aws_vpclattice_resource_configuration",
        "aws_ram_resource_share",
        "aws_ram_resource_association",
        "aws_ram_principal_association",
        "aws_ram_resource_share_accepter",
        "aws_vpc_endpoint",
        "aws_iam_role",
        "aws_iam_role_policy",
    }
    for r in plan.get("resource_changes", []):
        if r.get("mode") == "data":
            continue
        actions = r["change"]["actions"]
        if r["type"] not in allowed or "delete" in actions:
            raise Refused(
                "Plan contains deletion/replacement or an unexpected resource; review manually, not through this wrapper"
            )


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "command",
        choices=[
            "discover",
            "bootstrap-plan",
            "bootstrap-apply",
            "plan",
            "apply",
            "verify",
        ],
    )
    p.add_argument("--config", required=True, type=Path)
    p.add_argument(
        "--work-dir",
        required=True,
        type=Path,
        help="Private directory outside the checkout; reuse it for this connection",
    )
    p.add_argument(
        "--yes",
        action="store_true",
        help="Apply the exact previously reviewed saved plan",
    )
    for name in (
        "context",
        "namespace",
        "pod",
        "container",
        "target-namespace",
        "runtime-role-arn",
        "node",
        "target-pod",
        "target-container",
    ):
        p.add_argument("--" + name)
    args = p.parse_args()
    try:
        if args.command.endswith("apply") and not args.yes:
            raise Refused(
                "Applying requires --yes and a previously reviewed saved plan"
            )
        if args.command == "verify" and not all(
            (args.context, args.namespace, args.pod, args.target_namespace)
        ):
            raise Refused(
                "verify needs --context, --namespace, --pod and --target-namespace"
            )
        root = args.work_dir.resolve()
        if root.is_relative_to(HERE.parents[4]):
            raise Refused(
                "Keep private configuration, plans and state cache outside the repository"
            )
        if root in (Path("/"), Path.home(), Path("/tmp")) or args.work_dir.is_symlink():
            raise Refused("Choose a dedicated private working directory")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.stat().st_mode & 0o077:
            raise Refused("Working directory must have mode 0700")
        with (root / "connection.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(
                    "Another command is using this connection directory"
                ) from None
            connection = Connection(load_config(args.config), root)
            if args.command == "discover":
                connection.discover()
                print("Discovery saved privately. No network changes made.")
            elif args.command.endswith("plan"):
                connection.plan(args.command.startswith("bootstrap"))
            elif args.command.endswith("apply"):
                connection.apply(args.command.startswith("bootstrap"))
            else:
                connection.verify(args)
    except (Refused, OSError, KeyError, ValueError) as exc:
        print(f"Connection setup stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
