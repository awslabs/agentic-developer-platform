#!/usr/bin/env python3
"""Prepare only the canonical context-mcp image builder in its original backend."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("worker_door_installer", HERE / "deploy-worker-door.py")
door = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(door)
build, common = door.build, door.common
require, private_json = door.require, door.private_json
INFRA = door.CONTEXT / "terraform"
# All four current variable validations outside images_build's dependency
# graph. Storage inputs belong to the unselected storage module; parser-node
# inputs feed only the optional Kubernetes NodeClass/NodePool. Targeted plans retain
# these check declarations without expanding instances. This is not permission
# to ignore other checks, or to select any of their consumers.
UNSELECTED_CHECKS = {
    **{"module.product_context_storage.var." + name: ("module.product_context_storage", name)
       for name in ("alias_prefix", "managed_product_keys", "upload_origins")},
    "var.product_parser_nodes": (None, "product_parser_nodes"),
}


def plan_contract(document, *, account, region, environment, role_arn):
    # This is a named module-target plan. Terraform may mark a targeted plan
    # incomplete globally; the exact original three-resource boundary is the
    # completeness contract for this stage, never a general targeting escape.
    require(document.get("errored") is False and not document.get("deferred_changes"), "Builder plan is errored or deferred")
    rows = [row for row in document.get("resource_changes", []) if row.get("mode", "managed") == "managed"]
    require(len(rows) == 3 and {row["address"] for row in rows} == build.ADDRESSES, "Builder plan escapes its exact original module addresses")
    unselected_checks = []
    for row in document.get("checks", []):
        address = row.get("address", {}).get("to_display")
        instances = row.get("instances", [])
        require(isinstance(instances, list), "Builder plan has malformed check instances")
        if row.get("status") == "unknown" and address in UNSELECTED_CHECKS:
            check_module, check_name = UNSELECTED_CHECKS[address]
            expected = {"kind": "var", "name": check_name, "to_display": address}
            if check_module is not None:
                expected["module"] = check_module
            require(row["address"] == expected and not instances,
                    "Builder unknown check is not a pruned unselected variable")
            unselected_checks.append(address)
        else:
            require(row.get("status") == "pass" and all(isinstance(item, dict) and item.get("status") == "pass" for item in instances),
                    "Builder plan has an unresolved or failed selected check")
    name = f"adp-{environment}-agent-context-context-mcp"
    changes = []
    for row in rows:
        after, actions = row["change"].get("after") or {}, row["change"]["actions"]
        require(actions in (["no-op"], ["create"], ["update"]), "Builder plan deletes or replaces a resource")
        if row["type"] == "aws_ecr_repository":
            require(after.get("name") == name and after.get("image_tag_mutability") == "IMMUTABLE"
                    and after.get("force_delete") is False
                    and after["image_scanning_configuration"][0]["scan_on_push"] is True
                    and after["encryption_configuration"][0]["encryption_type"] == "KMS", "Builder repository ownership or protection changed")
        elif row["type"] == "aws_ecr_lifecycle_policy":
            require(after.get("repository") == name, "Builder lifecycle policy targets another repository")
            policy = json.loads(after["policy"])
            require(policy == build.lifecycle_policy(), "Builder lifecycle policy differs from its canonical retention")
        else:
            require(after.get("name") == name + "-build" and after.get("service_role") == role_arn, "Builder project uses another role or identity")
            source = after["source"][0]
            require(source["type"] == "S3" and source["buildspec"] == "codebuild/bs-agent-context-image.yml"
                    and source["location"] == f"adp-terraform-state-{account}/codebuild/src/{name}-build/explicit-source-required.zip",
                    "Builder source is not its canonical isolated-input contract")
            env = after["environment"][0]
            require(env["privileged_mode"] is True and env["type"] == "LINUX_CONTAINER"
                    and env["image"] == "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
                    and env["compute_type"] == "BUILD_GENERAL1_MEDIUM" and env["image_pull_credentials_type"] == "CODEBUILD"
                    and after["artifacts"][0]["type"] == "NO_ARTIFACTS" and after["build_timeout"] == 60
                    and after["logs_config"][0]["cloudwatch_logs"][0]["status"] == "ENABLED"
                    and after["logs_config"][0]["cloudwatch_logs"][0]["group_name"] == "/aws/codebuild/" + name + "-build"
                    and not after.get("vpc_config"), "Builder execution settings changed")
            values = {item["name"]: item for item in env["environment_variable"]}
            require(len(env["environment_variable"]) == 3 and set(values) == {"BUILD_DIR", "ECR_REPO", "AWS_REGION"}
                    and values["BUILD_DIR"]["value"] == "modules/agent-context/images/context-mcp"
                    and values["AWS_REGION"]["value"] == region and all(row["type"] == "PLAINTEXT" for row in values.values()),
                    "Builder environment escapes the selected image")
            expected_repo = f"{account}.dkr.ecr.{region}.amazonaws.com/{name}"
            require(values["ECR_REPO"].get("value") == expected_repo or
                    actions == ["create"] and values["ECR_REPO"].get("value") is None,
                    "Builder publishes to another repository")
            if actions != ["no-op"]:
                changes.append({"action": "iam:PassRole", "resource": role_arn, "service": "codebuild.amazonaws.com"})
    return {"pass_role": changes, "iam_resources": [], "target": "module.images_build",
            "unselected_unknown_checks": sorted(unselected_checks)}


class Installer(door.Installer):
    def record(self, stage, result):
        self.receipt["stages"][stage] = result
        private_json(self.work / "worker-door-build-install.json", self.receipt)
        print(f"Worker Door builder: {stage} {result.get('status', 'complete')}", flush=True)

    def discover(self):
        self.account, self.principal = self.args.account, self.identity()
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=door.ROOT, label="source").strip()
        inputs = ["modules/agent-context/terraform", "modules/agent-context/scripts/prepare-worker-door-build.py",
                  "modules/agent-context/scripts/deploy-worker-door.py", "modules/agent-context/scripts/worker_door_build.py",
                  "modules/source-control/gitlab/scripts/deploy-gitlab.py", "codebuild/bs-agent-context-image.yml"]
        require(not self.command(["git", "status", "--porcelain", "--untracked-files=all", "--", *inputs], cwd=door.ROOT, label="source-status").strip(),
                "Commit canonical builder source before planning")
        self.platform = self.read_state(f"{self.args.env}/platform/terraform.tfstate", "platform")
        self.binding = build.role_binding(self.platform)
        self.role_arn = self.binding["role"]["arn"]
        require(self.role_arn == f"arn:aws:iam::{self.account}:role/adp-{self.args.env}-codebuild-agent-context-context-mcp",
                "Build role belongs to another target")
        build.verify_role(self.client("iam"), self.binding)
        self.backend = {"bucket": self.bucket, "key": f"{self.args.env}/modules/agent-context/terraform.tfstate",
                        "region": self.args.region, "encrypt": True, "dynamodb_table": "adp-terraform-locks"}
        self.existing = self.read_state(self.backend["key"], "context-image-build", optional=True)
        self.owned = build.resources(self.existing)
        legacy = self.read_state(f"{self.args.env}/agent-context/terraform.tfstate", "legacy-context", optional=True)
        require(not any(row.get("mode", "managed") == "managed" for row in legacy.get("resources", [])),
                "Legacy agent-context resources require original-owner reconciliation")
        self.variables = {"account_id": self.account, "environment": self.args.env, "aws_region": self.args.region,
                          "image_names": ["context-mcp"]}
        private_json(self.work / "builder.tfvars.json", self.variables)
        private_json(self.work / "backend.json", self.backend)
        self.process_env["TF_DATA_DIR"] = str(self.work / "terraform-data")
        self.receipt.update(account_id=self.account, principal_arn=self.principal, source_sha=self.source,
                            image_build_started=False, authority_activation=False)
        self.verify_ownership()
        self.record("preflight", {"status": "passed", "role_arn": self.role_arn})

    def verify_ownership(self):
        from botocore.exceptions import ClientError
        name = f"adp-{self.args.env}-agent-context-context-mcp"
        try:
            repositories = self.client("ecr").describe_repositories(repositoryNames=[name])["repositories"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "RepositoryNotFoundException":
                raise
            repositories = []
        key = 'module.images_build.aws_ecr_repository.agent_context_images["context-mcp"]'
        require((not repositories and key not in self.owned) or (len(repositories) == 1 and key in self.owned
                and repositories[0]["repositoryArn"] == self.owned[key]["arn"]), "Image repository exists outside its original state or disappeared")
        if repositories:
            try:
                policy = self.client("ecr").get_lifecycle_policy(repositoryName=name)["lifecyclePolicyText"]
            except ClientError as error:
                if error.response["Error"]["Code"] != "LifecyclePolicyNotFoundException":
                    raise
                policy = None
            key = 'module.images_build.aws_ecr_lifecycle_policy.agent_context_images["context-mcp"]'
            require((policy is None and key not in self.owned) or (policy is not None and key in self.owned
                    and json.loads(policy) == json.loads(self.owned[key]["policy"])), "Image lifecycle ownership changed")
        projects = self.client("codebuild").batch_get_projects(names=[name + "-build"])["projects"]
        key = 'module.images_build.aws_codebuild_project.agent_context_images["context-mcp"]'
        require((not projects and key not in self.owned) or (len(projects) == 1 and key in self.owned
                and projects[0]["arn"] == self.owned[key]["arn"] and projects[0]["serviceRole"] == self.role_arn),
                "Build project exists outside its original state or changed role")
        if set(self.owned) == build.ADDRESSES:
            build.verify_resources(self.client, self.existing, account=self.account, region=self.args.region,
                                   environment=self.args.env, role_arn=self.role_arn)

    def verify_platform(self):
        require(self.identity() == self.principal, "Builder operator identity changed")
        before = self.receipt["platform_state"]
        raw = self.client("s3").get_object(Bucket=self.bucket, Key=before["key"], ExpectedBucketOwner=self.account)["Body"].read()
        require(hashlib.sha256(raw).hexdigest() == before["sha256"], "Original platform state changed during builder preparation")
        build.verify_role(self.client("iam"), self.binding)

    def plan(self):
        backend = self.work / "backend.tfvars"
        backend.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in self.backend.items()) + "\n")
        self.terraform(INFRA, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "builder-init")
        saved = self.work / "worker-door-build.tfplan"
        self.terraform(INFRA, ["plan", "-input=false", "-target=module.images_build", f"-var-file={self.work / 'builder.tfvars.json'}", f"-out={saved}"], "builder-plan")
        document = json.loads(self.terraform(INFRA, ["show", "-json", saved], "builder-plan-json"))
        private_json(self.work / "worker-door-build.plan.json", document)
        self.contract = plan_contract(document, account=self.account, region=self.args.region,
                                      environment=self.args.env, role_arn=self.role_arn)
        self.plan_sha = common.digest(saved)
        private_json(self.work / "access-prerequisites.json", {"account_id": self.account, "region": self.args.region,
            "environment": self.args.env, "principal_arn": self.principal, "backend": self.backend, "source_sha": self.source,
            "plan": str(saved), "plan_sha256": self.plan_sha, **self.contract})
        self.verify_platform()
        self.record("plan", {"status": "passed", "sha256": self.plan_sha})
        return saved

    def apply(self, saved):
        self.verify_platform()
        self.verify_ownership()
        require(common.digest(saved) == self.plan_sha, "Saved builder plan changed")
        for row in self.contract["pass_role"]:
            result = self.client("iam").simulate_principal_policy(PolicySourceArn=self.principal,
                ActionNames=["iam:PassRole"], ResourceArns=[row["resource"]],
                ContextEntries=[{"ContextKeyName": "iam:PassedToService", "ContextKeyValues": [row["service"]], "ContextKeyType": "string"},
                                {"ContextKeyName": "aws:CurrentTime", "ContextKeyValues": [datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")], "ContextKeyType": "date"}])["EvaluationResults"]
            private_json(self.work / "pass-role-simulation.json", result)
            require(result and all(item["EvalDecision"] == "allowed" for item in result), "Exact context-mcp CodeBuild PassRole prerequisite is missing")
        self.terraform(INFRA, ["apply", "-input=false", "-auto-approve", saved], "builder-apply")
        after = json.loads(self.terraform(INFRA, ["state", "pull"], "builder-state-after"))
        private_json(self.work / "context-image-build-state-after.json", after)
        require(after.get("lineage") and (not self.existing or after["lineage"] == self.existing["lineage"]), "Original builder state lineage changed")
        build.verify_resources(self.client, after, account=self.account, region=self.args.region,
                               environment=self.args.env, role_arn=self.role_arn)
        self.verify_platform()
        self.record("apply", {"status": "passed", "lineage": after["lineage"], "serial": after["serial"]})

    def run(self):
        with (self.work / "installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.discover()
            saved = self.plan()
            if self.args.plan_only:
                self.receipt["status"] = "planned"
            else:
                self.apply(saved)
                self.receipt["status"] = "prepared"
            private_json(self.work / "worker-door-build-install.json", self.receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", default="dev")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        directory = Path(args.work_dir).resolve()
        require(not directory.exists() or directory.is_dir() and not any(directory.iterdir()), "Use a fresh private builder evidence directory")
        require(os.environ.get("AWS_PROFILE"), "Select the confirmed account with AWS_PROFILE")
        require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.env)
                and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", args.region), "Invalid builder target")
        installer = Installer(args, {})
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt.update(status="failed", error_type=type(error).__name__)
            private_json(installer.work / "worker-door-build-install.json", installer.receipt)
        print(f"Worker Door builder failed: {error if isinstance(error, (common.InstallError, ValueError)) else type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
