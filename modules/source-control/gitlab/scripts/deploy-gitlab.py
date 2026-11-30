#!/usr/bin/env python3
"""Install the optional GitLab Product-home module from one release invocation.

All generated inputs, plans, state snapshots and receipts stay in a private work
directory. AWS_PROFILE selects the target. A failed stage never marks the module
enabled; rerunning converges the original state and preserves its data.
"""

from __future__ import annotations

import argparse
import base64
import copy
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

MODULE = Path(__file__).resolve().parents[1]
ROOT = MODULE.parents[2]
CONFIG_KEYS = {
    "instance_type", "root_volume_size", "root_volume_type", "gitlab_package_version",
    "gitlab_domain", "route53_zone_name", "certificate_arn", "backup_enabled",
    "backup_retention_days", "backup_schedule", "key_name", "runner_ca_exporter_role_name",
    "flow_engine_role_name", "container_registry_enabled", "container_registry_domain",
}
PACKAGE_VERSION = "19.5.1-ce.0"
ROUTE = "module.cloudfront.aws_cloudfront_distribution.frontend"
ORIGIN = "module.cloudfront.aws_cloudfront_vpc_origin.gitlab[0]"


class InstallError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise InstallError(message)


def private_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as handle:
        os.chmod(temporary, 0o600)
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_config(value, environment, region):
    require(environment in {"dev", "test", "prod"}, "GitLab environment must be dev, test or prod")
    require(re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", region), "Invalid AWS region")
    require(isinstance(value, dict), "GitLab config must be a JSON object")
    require(not (value.keys() - CONFIG_KEYS), "Unsupported GitLab config keys: " + ", ".join(sorted(value.keys() - CONFIG_KEYS)))
    for key, item in value.items():
        if key in {"root_volume_size", "backup_retention_days"}:
            require(type(item) is int and item >= (100 if key == "root_volume_size" else 31), f"Invalid {key}")
        elif key in {"backup_enabled", "container_registry_enabled"}:
            require(type(item) is bool, f"{key} must be a boolean")
        else:
            require(isinstance(item, str) and len(item) <= 253 and not any(ord(c) < 32 for c in item), f"Invalid {key}")
    for key in ("gitlab_domain", "route53_zone_name", "container_registry_domain"):
        if value.get(key):
            require(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*", value[key]), f"Invalid {key}")
    if "instance_type" in value:
        require(re.fullmatch(r"[a-z0-9]+\.[a-z0-9]+", value["instance_type"]), "Invalid instance_type")
    if "root_volume_type" in value:
        require(value["root_volume_type"] in {"gp3", "gp2"}, "root_volume_type must be gp3 or gp2")
    if "gitlab_package_version" in value:
        require(re.fullmatch(r"\d+\.\d+\.\d+-ce\.\d+", value["gitlab_package_version"]), "GitLab package must be an exact CE version")
    if value.get("certificate_arn"):
        require(re.fullmatch(r"arn:aws[a-z-]*:acm:[a-z0-9-]+:\d{12}:certificate/[a-f0-9-]+", value["certificate_arn"]), "Invalid certificate_arn")
    if value.get("runner_ca_exporter_role_name"):
        require(re.fullmatch(r"[A-Za-z0-9_+=,.@-]{1,64}", value["runner_ca_exporter_role_name"]), "runner_ca_exporter_role_name must name an existing IAM role (1–64 characters, not an ARN or path)")
    if value.get("flow_engine_role_name"):
        require(value["flow_engine_role_name"] == f"adp-{environment}-orchestration-tick-role", "flow_engine_role_name must name this environment's existing orchestration tick role")
    if "backup_schedule" in value:
        require(re.fullmatch(r"cron\([a-zA-Z0-9?*/#, -]+\)", value["backup_schedule"]), "backup_schedule must be an AWS cron expression")
    return value


def static_preflight(config, environment, region):
    validate_config(config, environment, region)
    for tool in ("aws", "terraform", "kubectl", "git", "python3"):
        require(shutil.which(tool), f"GitLab deployment requires {tool}")
    for module in ("boto3", "cryptography"):
        require(importlib.util.find_spec(module), f"GitLab deployment requires Python package {module}")


def state_output(state, name, default=None):
    return state.get("outputs", {}).get(name, {}).get("value", default)


def module_configuration(previous, config, environment, region, account):
    """Overlay public options without resetting retained runner or DNS bindings."""
    require(isinstance(previous, dict), "Invalid retained GitLab release configuration")
    validate_config(config, environment, region)
    variables = {"instance_type": "m6i.xlarge", "root_volume_size": 100, "root_volume_type": "gp3", "gitlab_package_version": PACKAGE_VERSION,
                 "route53_zone_name": f"{environment}.adp.internal", "gitlab_domain": f"gitlab.{environment}.adp.internal",
                 "backup_enabled": True, "container_registry_enabled": False, "container_registry_domain": "", "backup_retention_days": 90, "backup_schedule": "cron(0 2 * * ? *)",
                 "certificate_arn": "", "key_name": "", "runner_ca_exporter_role_name": "", "flow_engine_role_name": ""}
    variables.update(copy.deepcopy(previous))
    variables.update(config)
    validate_config({key: value for key, value in variables.items() if key in CONFIG_KEYS}, environment, region)
    if previous:
        require(variables["gitlab_package_version"] == previous.get("gitlab_package_version"), "Package upgrades require the GitLab supported upgrade path; this installer handles fresh/same-version convergence")
    if variables["certificate_arn"]:
        require(variables["certificate_arn"].split(":")[3:5] == [region, account], "Certificate belongs to another target")
    require(not variables["runner_ca_exporter_role_name"] or variables["certificate_arn"], "CA exporter requires an effective certificate_arn (selected or retained)")
    require(variables["gitlab_domain"].endswith("." + variables["route53_zone_name"]), "GitLab hostname must belong to its private zone")
    return variables


def discover_ca_exporter(iam, variables, account):
    """Select an existing isolated role; its identity and trust stay externally owned."""
    name = variables.get("runner_ca_exporter_role_name", "")
    if not name:
        return None
    role = iam.get_role(RoleName=name)["Role"]
    arn = role.get("Arn", "")
    require(role.get("RoleName") == name and arn.startswith(f"arn:aws:iam::{account}:role/")
            and arn.rsplit("/", 1)[-1] == name and role.get("RoleId"), "CA exporter role identity differs from the selected target")
    prefix = f"adp-{variables['environment']}-gitlab"
    reserved_names = {variables.get("runner_registrar_role_name"), variables.get("gateway_role_name"), prefix + "-instance", prefix + "-home-reconciler"}
    reserved_arns = set(variables.get("portal_operator_role_arns", [])) | set(variables.get("runner_registrar_admin_role_arns", [])) | set(variables.get("runner_manager_role_arns", {}).values())
    require(name not in reserved_names and arn not in reserved_arns, "CA exporter must be separate from operator, gateway, instance, reconciler, registrar and runner-manager roles")
    return {"role_name": name, "role_arn": arn, "role_id": role["RoleId"], "terraform_owned": False}


def runtime_manifest(previous=None, *, enable=False):
    """Keep other module selections when kubectl updates its last-applied body."""
    value = copy.deepcopy(previous) if previous else {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "adp-gitlab-runtime", "namespace": "adp-gateway", "labels": {"app.kubernetes.io/part-of": "adp-gitlab"}},
        "data": {},
    }
    metadata = value["metadata"]
    value["metadata"] = {key: metadata[key] for key in ("name", "namespace", "labels", "annotations") if key in metadata}
    value["metadata"].get("annotations", {}).pop("kubectl.kubernetes.io/last-applied-configuration", None)
    if enable:
        value.setdefault("data", {})["FEATURE_GITLAB_ENABLED"] = "true"
    return value


def changed_resources(plan):
    return [r for r in plan.get("resource_changes", []) if r.get("mode", "managed") == "managed" and r["change"]["actions"] != ["no-op"]]


def guard_plan(plan, *, routing=False):
    for resource in changed_resources(plan):
        actions = resource["change"]["actions"]
        require("delete" not in actions, f"Refusing deletion/replacement of {resource['address']}; GitLab data must be retained")
        if routing:
            require(resource["address"] in {ROUTE, ORIGIN}, f"Routing plan changes unrelated resource {resource['address']}")
            if resource["address"] == ROUTE:
                require(actions == ["update"], "GitLab must reuse the existing gateway distribution")
                before, after = resource["change"]["before"], resource["change"]["after"]
                require(routing_projection(before) == routing_projection(after, resource["change"].get("after_unknown")), "Routing plan changes existing CloudFront configuration outside GitLab")


def contains_unknown(value):
    if isinstance(value, dict):
        return any(contains_unknown(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_unknown(item) for item in value)
    return value is True


def routing_projection(value, unknown=None):
    require(isinstance(value, dict), "CloudFront configuration is unknown; refuse routing apply")
    value = copy.deepcopy(value)
    unknown = copy.deepcopy(unknown) if unknown is not None else {}
    require(isinstance(unknown, dict), "CloudFront configuration is unknown; refuse routing apply")
    for key in ("etag", "last_modified_time", "status", "in_progress_validation_batches", "trusted_signers", "trusted_key_groups"):
        value.pop(key, None)
        unknown.pop(key, None)
    for key, selector in (("origin", "origin_id"), ("ordered_cache_behavior", "path_pattern")):
        items, masks = value.get(key, []), unknown.get(key, [])
        require(isinstance(items, list) and isinstance(masks, list) and (not masks or len(masks) == len(items)), "CloudFront origin/behavior set is unknown; refuse routing apply")
        retained, retained_masks = [], []
        for index, item in enumerate(items):
            mask = masks[index] if masks else {}
            require(isinstance(mask, dict) and isinstance(item.get(selector), str) and not contains_unknown(mask.get(selector)), "CloudFront origin/behavior identity is unknown; refuse routing apply")
            selected = item[selector].endswith("-gitlab-origin") if key == "origin" else item[selector] == "/gitlab/*"
            if not selected:
                retained.append(item)
                retained_masks.append(mask)
        value[key], unknown[key] = retained, retained_masks
    require(not contains_unknown(unknown), "Retained CloudFront configuration is unknown; refuse routing apply")
    for origin in value["origin"]:
        # AWS returns an empty OAC ID on VPC origins. Provider 6.x rejects an
        # explicit empty ID (NoZeroValues), so omitted HCL plans known null.
        # Only these two absent representations are equivalent; a nonempty ID
        # or any unknown above must still block a changed routing plan.
        if origin.get("vpc_origin_config") and origin.get("origin_access_control_id") in (None, ""):
            origin["origin_access_control_id"] = None
    value["origin"].sort(key=lambda origin: origin["origin_id"])
    return value


def iam_manifest(plan, account, region, environment, principal):
    """Publish actual planned JSON, including explicit unknowns, never guessed grants."""
    resources = []
    for resource in plan.get("resource_changes", []):
        if resource["type"].startswith("aws_iam_"):
            change = resource["change"]
            resources.append({"address": resource["address"], "type": resource["type"], "actions": change["actions"], "after": change.get("after"), "after_unknown": change.get("after_unknown", {})})
    return {"account_id": account, "region": region, "environment": environment, "principal_arn": principal,
            "resources": resources, "pass_role": [{"role_arn": f"arn:aws:iam::{account}:role/adp-{environment}-gitlab-instance", "service": "ec2.amazonaws.com"}],
            "note": "after_unknown is authoritative. Materialize/import account prerequisites, then re-plan; never adopt temporary operator policies."}


def planned_iam_checks(plan, account, environment, gateway_role, *, role_arns=None):
    """Exact operator checks for this module; ordinary PowerUser services omitted."""
    checks = []
    prefix = f"adp-{environment}-gitlab"
    def add(action, resource, context=None):
        item = {"action": action, "resource": resource, "context": context or {}}
        if item not in checks:
            checks.append(item)
    def role_arn(name):
        return (role_arns or {}).get(name, f"arn:aws:iam::{account}:role/{name}")
    for item in changed_resources(plan):
        kind, name = item["type"], item.get("name", "")
        before, after = item["change"].get("before") or {}, item["change"].get("after") or {}
        create = item["change"]["actions"] == ["create"]
        if kind == "aws_iam_role":
            target = role_arn(after["name"])
            if create:
                add("iam:CreateRole", target)
            elif before.get("assume_role_policy") != after.get("assume_role_policy"):
                add("iam:UpdateAssumeRolePolicy", target)
            if after.get("tags_all") and (create or before.get("tags_all") != after.get("tags_all")):
                add("iam:TagRole", target)
        elif kind == "aws_iam_instance_profile":
            target = f"arn:aws:iam::{account}:instance-profile/{after['name']}"
            if create:
                add("iam:CreateInstanceProfile", target)
                add("iam:AddRoleToInstanceProfile", target)
            if after.get("tags_all") and (create or before.get("tags_all") != after.get("tags_all")):
                add("iam:TagInstanceProfile", target)
        elif kind in {"aws_iam_role_policy", "aws_iam_role_policy_attachment"}:
            if name in {"runner_ca_exporter", "runner_registrar"}:
                require(after.get("role"), "Existing runner role is unknown; resolve prerequisites before apply")
            role = after.get("role") or (gateway_role if name == "gateway_signing_key" else prefix + "-home-reconciler" if name == "home_reconciler" else prefix + "-instance")
            if kind == "aws_iam_role_policy":
                add("iam:PutRolePolicy", role_arn(role))
            else:
                require(after.get("policy_arn"), "Attachment policy ARN is unknown; materialize prerequisites before apply")
                add("iam:AttachRolePolicy", role_arn(role), {"iam:PolicyARN": after["policy_arn"]})
        elif kind == "aws_instance" and (create or before.get("iam_instance_profile") != after.get("iam_instance_profile")):
            add("iam:PassRole", role_arn(prefix + "-instance"), {"iam:PassedToService": "ec2.amazonaws.com"})
    return checks


def ca_exporter_prerequisite(plan, identity, environment):
    """Keep the exact planned inline policy separate from external role ownership."""
    address = "aws_iam_role_policy.runner_ca_exporter[0]"
    matches = [item for item in plan.get("resource_changes", []) if item["address"] == address]
    require(len(matches) == 1, "Selected CA exporter lacks one canonical inline-policy plan")
    change = matches[0]["change"]
    after, unknown = change.get("after") or {}, change.get("after_unknown", {})
    policy_name = f"adp-{environment}-gitlab-runner-ca-exporter"
    require(after.get("role") == identity["role_name"] and after.get("name") == policy_name
            and not contains_unknown(unknown.get("role")) and not contains_unknown(unknown.get("name")), "CA exporter policy identity differs from the selected role")
    known_policy = isinstance(after.get("policy"), str) and not contains_unknown(unknown.get("policy"))
    return {"existing_role": identity, "address": address, "actions": change["actions"],
            "policy_name": policy_name, "policy": json.loads(after["policy"]) if known_policy else None,
            "policy_materialized": known_policy, "after_unknown": unknown,
            "import_id": identity["role_name"] + ":" + policy_name,
            "checks": [] if change["actions"] == ["no-op"] else [{"action": "iam:PutRolePolicy", "resource": identity["role_arn"], "context": {}}],
            "note": "Only this inline policy belongs to the GitLab state. Preserve the existing role and trust. If access-owner provisioning is needed, materialize the exact policy, import this address into the original backend, and re-plan before apply. Never import the role or temporary operator IAM."}


def service_linked_requirements(plan, account):
    """Account-shared IAM dependencies hidden behind the planned service APIs."""
    registrations = [item["address"] for item in changed_resources(plan)
                     if item["type"] == "aws_ssm_maintenance_window_task"
                     and "create" in item["change"]["actions"]
                     and not (item["change"].get("after") or {}).get("service_role_arn")]
    if not registrations:
        return []
    # RegisterTaskWithMaintenanceWindow creates this role implicitly when no
    # service role is supplied. It is account-shared and must never be imported
    # into, created directly by, or deleted with this GitLab Terraform state.
    return [{"service": "ssm.amazonaws.com", "role_name": "AWSServiceRoleForAmazonSSM",
             "role_arn": f"arn:aws:iam::{account}:role/aws-service-role/ssm.amazonaws.com/AWSServiceRoleForAmazonSSM",
             "required_by": registrations}]


def discover_service_linked_roles(iam, requirements):
    from botocore.exceptions import ClientError
    checks, roles = [], []
    for requirement in requirements:
        try:
            role = iam.get_role(RoleName=requirement["role_name"])["Role"]
        except ClientError as error:
            # A denied read is not evidence that the role is absent.
            if error.response["Error"]["Code"] != "NoSuchEntity":
                raise
            exists = False
        else:
            require(role.get("Arn") == requirement["role_arn"], "Shared service-linked role has an unexpected ARN; reconcile its account ownership before apply")
            exists = True
        roles.append({**requirement, "exists": exists, "terraform_owned": False})
        # Existence is inventory, not authorization. SSM's implicit-role task
        # registration can require this permission even when GetRole confirms
        # the shared role exists. Always check the exact service-scoped action
        # before the planned registration; never create the role directly here.
        checks.append({"action": "iam:CreateServiceLinkedRole", "resource": requirement["role_arn"], "context": {"iam:AWSServiceName": requirement["service"]}})
    return {"roles": roles, "checks": checks}


class Installer:
    def __init__(self, args, config):
        import boto3
        self.args, self.config = args, config
        self.session = boto3.Session(region_name=args.region)
        self.work = Path(args.work_dir or ROOT / ".adp-gitlab" / args.env).resolve()
        self.work.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.work, 0o700)
        self.receipt = {"status": "running", "environment": args.env, "region": args.region, "stages": {}}
        self.command_index = 0
        self.process_env = {**os.environ, "AWS_REGION": args.region, "AWS_DEFAULT_REGION": args.region, "TF_IN_AUTOMATION": "true", "TF_INPUT": "0"}

    def client(self, name):
        return self.session.client(name)

    def record(self, stage, result):
        self.receipt["stages"][stage] = result
        private_json(self.work / "gitlab-install.json", self.receipt)
        print(f"GitLab: {stage} {result.get('status', 'complete')}", flush=True)

    def command(self, args, *, cwd=None, input_text=None, label="command"):
        self.command_index += 1
        result = subprocess.run([str(a) for a in args], cwd=cwd, env=self.process_env, input=input_text, capture_output=True, text=True)
        path = self.work / f"{self.command_index:03d}-{label}.log"
        path.write_text(result.stdout + result.stderr)
        path.chmod(0o600)
        require(result.returncode == 0, f"{label} failed (exit {result.returncode}); inspect private log {path}")
        return result.stdout

    def kubectl(self, args, **kwargs):
        return self.command(["kubectl", "--kubeconfig", self.work / "kubeconfig", "--request-timeout=45s", "-n", "adp-gateway", *args], **kwargs)

    def read_state(self, key, label, *, optional=False):
        from botocore.exceptions import ClientError
        try:
            response = self.client("s3").get_object(Bucket=self.bucket, Key=key, ExpectedBucketOwner=self.account)
        except ClientError as error:
            if optional and error.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return {}
            raise
        body = response["Body"].read()
        state = json.loads(body)
        require(state.get("lineage") and isinstance(state.get("serial"), int), f"Invalid {label} Terraform state")
        private_json(self.work / f"{label}-state-before.json", state)
        self.receipt[f"{label}_state"] = {"key": key, "lineage": state["lineage"], "serial": state["serial"], "sha256": hashlib.sha256(body).hexdigest()}
        return state

    def discover(self):
        caller = self.client("sts").get_caller_identity()
        self.account = caller["Account"]
        require(re.fullmatch(r"\d{12}", self.account), "Invalid AWS account")
        role_match = re.fullmatch(r"arn:aws:sts::\d{12}:assumed-role/([^/]+)/[^/]+", caller["Arn"])
        require(role_match, "GitLab portal bootstrap requires an assumed IAM operator role")
        self.principal = self.client("iam").get_role(RoleName=role_match.group(1))["Role"]["Arn"]
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=ROOT, label="source").strip()
        self.receipt.update(account_id=self.account, principal_arn=self.principal, source_sha=self.source)
        platform = self.read_state(f"{self.args.env}/platform/terraform.tfstate", "platform")
        gateway = self.read_state(f"{self.args.env}/modules/gateway/terraform.tfstate", "gateway")
        existing = self.read_state(f"{self.args.env}/modules/gitlab/terraform.tfstate", "gitlab", optional=True)
        self.existing = existing
        cluster = state_output(platform, "eks_cluster_name")
        self.vpc = state_output(platform, "vpc_id")
        require(cluster and self.vpc, "Existing platform state lacks EKS/VPC outputs")
        live_cluster = self.client("eks").describe_cluster(name=cluster)["cluster"]
        require(live_cluster["arn"].split(":")[4] == self.account and live_cluster["resourcesVpcConfig"]["vpcId"] == self.vpc, "EKS target differs from original platform state")
        self.command(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", self.args.region, "--kubeconfig", self.work / "kubeconfig"], label="kubeconfig")
        deployment = json.loads(self.kubectl(["get", "deployment", "bedrockgateway", "-o", "json"], label="gateway-deployment"))
        require(deployment.get("status", {}).get("readyReplicas", 0) == deployment["spec"]["replicas"] > 0, "Gateway must be healthy before adding GitLab")
        self.image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        require(re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", self.image), "Gateway must run an immutable image digest")
        require(self.image.startswith(f"{self.account}.dkr.ecr.{self.args.region}.amazonaws.com/"), "Gateway image belongs to a different target")
        service_account = deployment["spec"]["template"]["spec"]["serviceAccountName"]
        account = json.loads(self.kubectl(["get", "serviceaccount", service_account, "-o", "json"], label="gateway-service-account"))
        gateway_role = account["metadata"]["annotations"]["eks.amazonaws.com/role-arn"]
        require(gateway_role.startswith(f"arn:aws:iam::{self.account}:role/"), "Gateway role belongs to a different account")
        data = json.loads(self.kubectl(["get", "configmap", "bedrockgateway-config", "-o", "json"], label="gateway-runtime"))["data"]
        from botocore.exceptions import ClientError
        try:
            profile_selection = self.client("ssm").get_parameter(Name=f"/adp/{self.args.env}/gateway/product-profile-enabled")["Parameter"]["Value"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "ParameterNotFound":
                raise
            profile_selection = "false"
        require(profile_selection == "true", "GitLab Product homes require Product profiles; deploy the core with --product-profile on first")
        env = deployment["spec"]["template"]["spec"]["containers"][0].get("env", [])
        require(any(v.get("name") == "BG_PRODUCT_PROFILE_ENABLED" and v.get("value") == "true" for v in env), "Gateway Product profile admission is not active")
        schema_check = """import asyncio
from sqlalchemy import text
from src.gitlab import homes, home_models
from src.shared.database import get_session_factory
async def main():
 async with get_session_factory()() as db:
  for name in ('products','product_gitlab_homes','product_gitlab_automation'):
   if not await db.scalar(text('SELECT to_regclass(:name)'), {'name':name}):
    raise SystemExit('GitLab requires the matching gateway database migrations')
asyncio.run(main())
"""
        self.kubectl(["exec", "deployment/bedrockgateway", "--", "python", "-c", schema_check], label="gateway-gitlab-schema")
        require(data.get("BG_RDS_IAM_AUTH") == "true", "GitLab reconciler requires existing gateway RDS IAM authentication")
        db_id = state_output(gateway, "rds_instance_id")
        require(db_id, "Gateway state lacks RDS instance identity")
        identifiers = [i["attributes"].get("identifier") for r in gateway.get("resources", []) if r.get("type") == "aws_db_instance" for i in r.get("instances", []) if i.get("attributes", {}).get("address") == data["BG_RDS_HOST"]]
        require(len(identifiers) == 1 and identifiers[0], "Original gateway state lacks one matching database identifier")
        db = self.client("rds").describe_db_instances(DBInstanceIdentifier=identifiers[0])["DBInstances"][0]
        require(db_id in {db["DBInstanceIdentifier"], db["DbiResourceId"]}, "Gateway database identity changed from original state")
        require(db["Endpoint"]["Address"] == data["BG_RDS_HOST"], "Gateway runtime and original database state disagree")
        self.domain = state_output(gateway, "frontend_cloudfront_domain_name")
        self.distribution_id = state_output(gateway, "frontend_cloudfront_distribution_id")
        require(re.fullmatch(r"[a-z0-9]+\.cloudfront\.net", self.domain or ""), "Gateway CloudFront domain missing")
        self.portal_url = "https://" + self.domain
        self.receipt.update(gateway_image=self.image, gitlab_url=self.portal_url + "/gitlab/")
        previous = state_output(existing, "release_configuration", {})
        installed = [r for r in existing.get("resources", []) if r.get("mode", "managed") == "managed" and r.get("type") == "aws_instance" and r.get("name") == "gitlab" and r.get("instances")]
        require(not installed or previous, "Legacy GitLab state lacks retained installer inputs; reconcile its reviewed configuration before updating")
        if not installed:
            instances = self.client("ec2").describe_instances(Filters=[{"Name": "tag:Module", "Values": ["gitlab"]}, {"Name": "tag:Environment", "Values": [self.args.env]}, {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])["Reservations"]
            volumes = self.client("ec2").describe_volumes(Filters=[{"Name": "tag:Module", "Values": ["gitlab"]}, {"Name": "tag:Environment", "Values": [self.args.env]}])["Volumes"]
            require(not any(r.get("Instances") for r in instances) and not volumes, "GitLab instances or retained data volumes exist outside the selected state; reconcile ownership/restore before a fresh install")
        variables = module_configuration(previous, self.config, self.args.env, self.args.region, self.account)
        if "create_private_zone" not in variables:
            zones = self.client("route53").list_hosted_zones_by_vpc(VPCId=self.vpc, VPCRegion=self.args.region)["HostedZoneSummaries"]
            matches = [z for z in zones if z["Name"].rstrip(".") == variables["route53_zone_name"]]
            require(len(matches) <= 1, "Ambiguous private GitLab DNS zone")
            variables["create_private_zone"] = not bool(matches)
        operators = set(previous.get("portal_operator_role_arns", [])) | {self.principal}
        endpoint_groups = set()
        endpoints = self.client("ec2").describe_vpc_endpoints(Filters=[{"Name": "vpc-id", "Values": [self.vpc]}, {"Name": "service-name", "Values": [f"com.amazonaws.{self.args.region}.secretsmanager"]}])["VpcEndpoints"]
        for endpoint in endpoints:
            if endpoint.get("PrivateDnsEnabled"):
                endpoint_groups.update(g["GroupId"] for g in endpoint["Groups"])
        service_sg = self.client("ec2").describe_security_groups(Filters=[{"Name": "vpc-id", "Values": [self.vpc]}, {"Name": "group-name", "Values": ["CloudFront-VPCOrigins-Service-SG"]}])["SecurityGroups"]
        require(len(service_sg) == 1, "Existing gateway CloudFront VPC origin must be ready before GitLab")
        variables.update(environment=self.args.env, aws_region=self.args.region, cloudfront_domain=self.domain,
                         cognito_user_pool_id=state_output(gateway, "cognito_user_pool_id"), cognito_domain=state_output(gateway, "cognito_domain"),
                         gateway_role_name=gateway_role.rsplit("/", 1)[-1], portal_operator_role_arns=sorted(operators),
                         eks_oidc_provider_arn=state_output(platform, "eks_oidc_provider_arn"),
                         reconciler_database_resource_arn=f"arn:aws:rds-db:{self.args.region}:{self.account}:dbuser:{db['DbiResourceId']}/{data['BG_RDS_USERNAME']}",
                         enable_cloudfront_vpc_origin_ingress=True, secretsmanager_endpoint_security_group_ids=sorted(endpoint_groups), portal_sso_enabled=False)
        self.variables = variables
        self.ca_exporter_role = discover_ca_exporter(self.client("iam"), variables, self.account)
        self.role_arns = {variables["gateway_role_name"]: gateway_role}
        if self.ca_exporter_role:
            self.role_arns[self.ca_exporter_role["role_name"]] = self.ca_exporter_role["role_arn"]
            private_json(self.work / "ca-exporter-role.json", self.ca_exporter_role)
        private_json(self.work / "gitlab.tfvars.json", variables)
        private_json(self.work / "backend.json", {"bucket": self.bucket, "key": f"{self.args.env}/modules/gitlab/terraform.tfstate", "region": self.args.region, "encrypt": True, "dynamodb_table": "adp-terraform-locks"})
        self.verify_bootstrap_source()
        self.record("preflight", {"status": "passed", "new_module": not bool(existing), "private_zone_created_by_module": variables["create_private_zone"]})

    def verify_bootstrap_source(self):
        source = (MODULE / "infra/user_data.sh").read_text()
        expected = re.search(r'GITLAB_REPO_SHA256="([a-f0-9]{64})"', source).group(1)
        request = urllib.request.Request("https://packages.gitlab.com/install/repositories/gitlab/gitlab-ce/script.deb.sh")
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read(256_001)
        require(len(body) <= 256_000 and hashlib.sha256(body).hexdigest() == expected, "GitLab vendor bootstrap changed; review the pinned script before deployment")

    def terraform(self, root, args, label):
        return self.command(["terraform", f"-chdir={root}", *args], label=label)

    def plan_module(self):
        root = MODULE / "infra"
        backend = self.work / "backend.tfvars"
        backend.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in json.loads((self.work / "backend.json").read_text()).items()) + "\n")
        backend.chmod(0o600)
        self.terraform(root, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "gitlab-init")
        plan = self.work / "gitlab.tfplan"
        self.terraform(root, ["plan", "-input=false", f"-var-file={self.work / 'gitlab.tfvars.json'}", f"-out={plan}"], "gitlab-plan")
        plan.chmod(0o600)
        document = json.loads(self.terraform(root, ["show", "-json", plan], "gitlab-plan-json"))
        private_json(self.work / "gitlab.plan.json", document)
        guard_plan(document)
        self.base_iam_checks = planned_iam_checks(document, self.account, self.args.env, self.variables["gateway_role_name"], role_arns=getattr(self, "role_arns", {}))
        self.required_service_linked_roles = service_linked_requirements(document, self.account)
        shared = discover_service_linked_roles(self.client("iam"), self.required_service_linked_roles)
        private_json(self.work / "service-linked-prerequisites.json", shared)
        manifest = iam_manifest(document, self.account, self.args.region, self.args.env, self.principal)
        manifest["shared_service_linked_roles"] = shared["roles"]
        if getattr(self, "ca_exporter_role", None):
            exporter = ca_exporter_prerequisite(document, self.ca_exporter_role, self.args.env)
            exporter.update(account_id=self.account, region=self.args.region, principal_arn=self.principal,
                            source_sha=self.source, plan_sha256=digest(plan), inputs_sha256=digest(self.work / "gitlab.tfvars.json"),
                            backend=json.loads((self.work / "backend.json").read_text()))
            private_json(self.work / "ca-exporter-prerequisites.json", exporter)
            manifest["ca_exporter_prerequisites_path"] = str(self.work / "ca-exporter-prerequisites.json")
        private_json(self.work / "iam-prerequisites.json", manifest)
        self.iam_checks = self.base_iam_checks + shared["checks"]
        private_json(self.work / "iam-access-request.json", {"principal_arn": self.principal, "checks": self.iam_checks})
        self.record("infrastructure-plan", {"status": "passed", "plan_sha256": digest(plan), "resource_changes": len(changed_resources(document))})
        return plan

    def apply_module(self, plan):
        require(digest(plan) == self.receipt["stages"]["infrastructure-plan"]["plan_sha256"], "Saved module plan changed")
        iam = self.client("iam")
        if getattr(self, "ca_exporter_role", None):
            observed = discover_ca_exporter(iam, self.variables, self.account)
            private_json(self.work / "ca-exporter-role-before-apply.json", observed)
            require(observed == self.ca_exporter_role, "CA exporter role changed since planning; re-plan before apply")
        # Refresh the shared-role inventory, but check the planned service API's
        # authorization regardless of presence. Supplying a shared role does not
        # establish permission to register a task through the implicit-role path.
        shared = discover_service_linked_roles(iam, getattr(self, "required_service_linked_roles", []))
        private_json(self.work / "service-linked-prerequisites-before-apply.json", shared)
        checks = getattr(self, "base_iam_checks", self.iam_checks) + shared["checks"]
        results = []
        for check in checks:
            # IAM simulation does not populate request time automatically. Use
            # the real current UTC instant for each check so temporary grants
            # work within their window and expired grants still fail closed.
            current_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            context_entries = [{"ContextKeyName": key, "ContextKeyValues": [value], "ContextKeyType": "string"} for key, value in check["context"].items() if key != "aws:CurrentTime"]
            context_entries.append({"ContextKeyName": "aws:CurrentTime", "ContextKeyValues": [current_time], "ContextKeyType": "date"})
            result = iam.simulate_principal_policy(PolicySourceArn=self.principal, ActionNames=[check["action"]], ResourceArns=[check["resource"]], ContextEntries=context_entries)
            evaluations = result["EvaluationResults"]
            results.append({**check, "simulated_at": current_time, "context_entries": context_entries, "allowed": bool(evaluations) and all(v["EvalDecision"] == "allowed" for v in evaluations), "evaluations": evaluations})
        private_json(self.work / "iam-access-check.json", {"principal_arn": self.principal, "checks": results})
        require(all(r["allowed"] for r in results), f"Scoped IAM prerequisites are not ready; see {self.work / 'iam-access-check.json'}; no infrastructure applied")
        self.terraform(MODULE / "infra", ["apply", "-input=false", "-auto-approve", plan], "gitlab-apply")
        outputs = json.loads(self.terraform(MODULE / "infra", ["output", "-json"], "gitlab-outputs"))
        self.outputs = {name: value["value"] for name, value in outputs.items()}
        self.instance = self.outputs["instance_id"]
        self.receipt.update(instance_id=self.instance, backup_bucket=self.outputs["backup_bucket_name"])
        self.record("infrastructure", {"status": "complete", "instance_id": self.instance})

    def wait_for(self, label, predicate, timeout=1800):
        deadline = time.monotonic() + timeout
        last_report = 0
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            if time.monotonic() - last_report >= 30:
                print(f"GitLab: waiting for {label}", flush=True)
                last_report = time.monotonic()
            time.sleep(5)
        raise InstallError(f"Timed out waiting for {label}")

    def host_command(self, script, label, timeout=3600):
        from botocore.exceptions import ClientError
        ssm = self.client("ssm")
        receipt_path = self.work / f"host-{label}.json"
        script_hash = hashlib.sha256(script.encode()).hexdigest()
        command_id = None
        if receipt_path.is_file():
            previous = json.loads(receipt_path.read_text())
            if previous.get("instance_id") == self.instance and previous.get("status") in {"Dispatched", "Pending", "InProgress", "Delayed", "Cancelling"}:
                require(previous.get("script_sha256") == script_hash, "An earlier host operation must settle before a different bootstrap can run")
                command_id = previous["command_id"]
        if command_id is None:
            # A retained receipt may live in an earlier release checkout. Never
            # start a second bootstrap over an existing active host operation.
            active = [c for c in ssm.list_commands(InstanceId=self.instance, MaxResults=50)["Commands"] if c.get("Comment", "").startswith("ADP GitLab ") and c.get("Status") in {"Pending", "InProgress", "Delayed", "Cancelling"}]
            require(not active, "An earlier GitLab SSM operation is active; retain its command binding and wait before replay")
            result = ssm.send_command(InstanceIds=[self.instance], DocumentName="AWS-RunShellScript", Parameters={"commands": [script], "executionTimeout": [str(timeout)]}, TimeoutSeconds=120, Comment=f"ADP GitLab {label} {self.source[:12]}")
            command_id = result["Command"]["CommandId"]
        private_json(receipt_path, {"command_id": command_id, "instance_id": self.instance, "script_sha256": script_hash, "status": "Dispatched"})
        def completed():
            try:
                value = ssm.get_command_invocation(CommandId=command_id, InstanceId=self.instance)
            except ClientError as error:
                if error.response["Error"]["Code"] == "InvocationDoesNotExist":
                    return False
                raise
            if value["Status"] in {"Pending", "InProgress", "Delayed", "Cancelling"}:
                return False
            private_json(receipt_path, {"command_id": command_id, "instance_id": self.instance, "script_sha256": script_hash, "status": value["Status"], "response_code": value["ResponseCode"]})
            require(value["Status"] == "Success", f"Host {label} failed; command {command_id}; inspect root-only /var/log/adp-gitlab-bootstrap.log")
            return value
        return self.wait_for(label, completed, timeout=timeout + 120)

    def bootstrap_host(self):
        ssm = self.client("ssm")
        def online():
            values = ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [self.instance]}])["InstanceInformationList"]
            return bool(values and values[0]["PingStatus"] == "Online")
        self.wait_for("SSM management", online)
        self.command(["python3", MODULE / "scripts/provision-jwt-keys.py", "--environment", self.args.env, "--region", self.args.region], label="signing-key")
        # The successful saved-plan apply supplies these exact selected-source
        # outputs. EC2 keeps its original birth script so changing source does
        # not restart the stateful host or rewrite its first-boot evidence.
        selected_bootstrap = self.outputs["bootstrap_script"].encode()
        require(hashlib.sha256(selected_bootstrap).hexdigest() == self.outputs.get("bootstrap_sha256"), "Selected bootstrap bytes differ from the Terraform source hash")
        files = {name: base64.b64encode((MODULE / path).read_bytes()).decode() for name, path in {
            "configure-portal-sso.py": "scripts/configure-portal-sso.py", "seed-reconciler-token.py": "scripts/seed-reconciler-token.py",
            "seed-root-credential.py": "scripts/seed-root-credential.py", "verify-host.py": "scripts/verify-host.py",
            "complete-first-boot.py": "scripts/complete-first-boot.py",
            "adp_jwt_validation.rb": "infra/templates/adp_jwt_validation.rb", "adp_cli_oauth.rb": "infra/templates/adp_cli_oauth.rb"}.items()}
        files["selected-first-boot.sh"] = base64.b64encode(selected_bootstrap).decode()
        bundle = base64.b64encode(gzip.compress(json.dumps(files, sort_keys=True).encode(), mtime=0)).decode()
        environment, region = shlex.quote(self.args.env), shlex.quote(self.args.region)
        root_credential = (f"python3 /opt/adp-gitlab/seed-root-credential.py --environment {environment} --region {region}"
                           if self.variables.get("root_password_bootstrap_managed", True) else "# Retained external break-glass credential ownership; no root bootstrap.")
        script = f"""#!/bin/bash
set -euo pipefail
umask 077
exec > /var/log/adp-gitlab-bootstrap.log 2>&1
install -d -m 0700 /opt/adp-gitlab
python3 - <<'ADP_FILES'
import base64, gzip, json
from pathlib import Path
for name, content in json.loads(gzip.decompress(base64.b64decode('{bundle}'))).items():
    path = Path('/opt/adp-gitlab') / name
    path.write_bytes(base64.b64decode(content))
    path.chmod(0o600)
ADP_FILES
python3 /opt/adp-gitlab/complete-first-boot.py --bootstrap /opt/adp-gitlab/selected-first-boot.sh --sha256 {shlex.quote(self.outputs['bootstrap_sha256'])} --version {shlex.quote(self.variables['gitlab_package_version'])} --portal-url {shlex.quote(self.portal_url)} --instance-id {shlex.quote(self.instance)}
test -f /var/log/gitlab-install.log
test "$(dpkg-query -W -f='${{Version}}' gitlab-ce)" = {shlex.quote(self.variables['gitlab_package_version'])}
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3-boto3
{root_credential}
python3 /opt/adp-gitlab/configure-portal-sso.py --environment {environment} --region {region} --portal-url {shlex.quote(self.portal_url)} --guard-file /opt/adp-gitlab/adp_jwt_validation.rb
python3 /opt/adp-gitlab/seed-reconciler-token.py --environment {environment} --region {region}
rm -f /etc/cron.d/gitlab-backup
python3 /opt/adp-gitlab/verify-host.py --environment {environment} --region {region} --version {shlex.quote(self.variables['gitlab_package_version'])}
"""
        self.host_command(script, "bootstrap")
        self.record("host-bootstrap", {"status": "passed", "package_version": self.variables["gitlab_package_version"]})

    def route_gateway(self):
        directory = self.work / "gateway-routing"
        # Recover target inputs after the completed core stage. Never use the
        # checked-in demo tfvars or a pre-upgrade snapshot for this shared owner.
        self.command(["python3", ROOT / "platform/scripts/upgrade-state.py", "prepare", "--environment", self.args.env, "--region", self.args.region, "--account", self.account, "--directory", directory], label="gateway-routing-inputs")
        config = directory / "gateway.tfvars.json"
        require(config.is_file(), "Gateway state helper did not return target inputs")
        root = ROOT / "modules/gateway/infra"
        backend = self.work / "gateway-backend.tfvars"
        backend.write_text(f'bucket = "{self.bucket}"\nkey = "{self.args.env}/modules/gateway/terraform.tfstate"\nregion = "{self.args.region}"\nencrypt = true\ndynamodb_table = "adp-terraform-locks"\n')
        backend.chmod(0o600)
        self.terraform(root, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "gateway-routing-init")
        # Materialize the new VPC origin first. Otherwise Terraform's set-valued
        # distribution origins remain unknown and cannot be compared safely.
        for label, target in (("gitlab-origin", ORIGIN), ("gateway-routing", ROUTE)):
            plan = self.work / f"{label}.tfplan"
            self.terraform(root, ["plan", "-input=false", f"-var-file={config}", f"-var=gitlab_origin_dns={self.outputs['alb_dns_name']}", f"-var=gitlab_origin_arn={self.outputs['alb_arn']}", f"-target={target}", f"-out={plan}"], label + "-plan")
            plan.chmod(0o600)
            document = json.loads(self.terraform(root, ["show", "-json", plan], label + "-plan-json"))
            private_json(self.work / f"{label}.plan.json", document)
            guard_plan(document, routing=True)
            if target == ORIGIN:
                require(all(r["address"] == ORIGIN for r in changed_resources(document)), "Origin preparation cannot change the distribution")
            self.terraform(root, ["apply", "-input=false", "-auto-approve", plan], label + "-apply")
            self.record(label, {"status": "complete", "plan_sha256": digest(plan)})

    def probe_public(self):
        # An unsigned CLI assertion must reach the installed receiver and be
        # rejected as JSON. A SPA fallback's HTTP 200 cannot pass this check.
        request = urllib.request.Request(self.portal_url + "/gitlab/-/adp/cli/token", data=b'{"assertion":"invalid"}', headers={"Content-Type": "application/json"}, method="POST")
        def ready():
            try:
                try:
                    response = urllib.request.urlopen(request, timeout=20)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    body = response.read(65536)
                    if response.status != 401 or "application/json" not in response.headers.get("Content-Type", ""):
                        return False
                    return json.loads(body) == {"error": "invalid_grant"}
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                return False
        self.wait_for("GitLab's public CLI receiver", ready, timeout=300)

    def reconcile(self):
        template = (MODULE / "infra/home-reconciler.yaml").read_text().replace("REPLACE_WITH_RECONCILER_ROLE_ARN", self.outputs["home_reconciler_role_arn"]).replace("REPLACE_WITH_GATEWAY_IMAGE", self.image)
        self.kubectl(["apply", "-f", "-"], input_text=template, label="reconciler-apply")
        self.kubectl(["rollout", "status", "deployment/gitlab-home-reconciler", "--timeout=300s"], label="reconciler-rollout")
        # An explicit pass catches global AWS/API failures; product-level errors
        # are checked independently in SQL rather than trusting process exit 0.
        def worker_pass():
            try:
                self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-m", "src.gitlab.home_worker", "--once"], label="reconciler-pass")
                return True
            except InstallError:
                return False
        self.wait_for("reconciler AWS and provider readiness", worker_pass, timeout=180)
        check = """import asyncio,json
from sqlalchemy import text
from src.shared.database import get_session_factory
async def main():
 async with get_session_factory()() as db:
  missing=await db.scalar(text(\"SELECT count(*) FROM products p LEFT JOIN product_gitlab_homes h ON h.tenant_id=p.tenant_id AND h.product_id=p.id WHERE h.product_id IS NULL OR h.status NOT IN ('ready','archived') OR h.checked_at IS NULL OR h.checked_at < now() - interval '3 minutes'\"))
  print(json.dumps({'pending_or_failed':missing}))
asyncio.run(main())
"""
        def reconciled():
            result = self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", check], label="reconciler-readback")
            return json.loads(result.strip().splitlines()[-1])["pending_or_failed"] == 0
        self.wait_for("all Product homes to reconcile", reconciled, timeout=900)
        self.record("product-reconciliation", {"status": "passed"})

    def activate(self):
        from botocore.exceptions import ClientError
        self.probe_public()
        ssm = self.client("ssm")
        marker_name = f"/adp/{self.args.env}/gitlab/enabled"
        def read_marker():
            try:
                return ssm.get_parameter(Name=marker_name)["Parameter"]["Value"]
            except ClientError as error:
                if error.response["Error"]["Code"] == "ParameterNotFound":
                    return None
                raise
        previous_marker = read_marker()
        previous = self.kubectl(["get", "configmap", "adp-gitlab-runtime", "--ignore-not-found", "-o", "json"], label="runtime-before").strip()
        private_json(self.work / "runtime-before.json", json.loads(previous) if previous else None)
        private_json(self.work / "selection-before.json", {"parameter": marker_name, "value": previous_marker})
        try:
            desired = runtime_manifest(json.loads(previous) if previous else None, enable=True)
            self.kubectl(["apply", "-f", "-"], input_text=json.dumps(desired), label="runtime-enable")
            self.kubectl(["rollout", "restart", "deployment/bedrockgateway"], label="gateway-restart")
            self.kubectl(["rollout", "status", "deployment/bedrockgateway", "--timeout=300s"], label="gateway-rollout")
            verify = "import os; assert os.environ.get('FEATURE_GITLAB_ENABLED') == 'true'"
            self.kubectl(["exec", "deployment/bedrockgateway", "--", "python", "-c", verify], label="runtime-readback")
            with urllib.request.urlopen(self.portal_url + "/api/health", timeout=30) as response:
                require(json.load(response).get("status") == "healthy", "Gateway health failed after GitLab activation")
            ssm.put_parameter(Name=marker_name, Type="String", Value="true", Overwrite=True)
            require(read_marker() == "true", "GitLab module selection did not persist")
        except Exception:
            if previous:
                restored = runtime_manifest(json.loads(previous))
                self.kubectl(["apply", "-f", "-"], input_text=json.dumps(restored), label="runtime-restore")
            else:
                self.kubectl(["delete", "configmap", "adp-gitlab-runtime", "--ignore-not-found"], label="runtime-disable")
            self.kubectl(["rollout", "restart", "deployment/bedrockgateway"], label="runtime-restore-restart")
            self.kubectl(["rollout", "status", "deployment/bedrockgateway", "--timeout=300s"], label="runtime-restore-rollout")
            actual = self.kubectl(["get", "configmap", "adp-gitlab-runtime", "--ignore-not-found", "-o", "json"], label="runtime-restored-readback").strip()
            require((json.loads(actual).get("data", {}) if actual else None) == (json.loads(previous).get("data", {}) if previous else None), "Previous GitLab activation could not be restored")
            # Read back a potentially uncertain write before deciding whether
            # this operation must restore or remove its own selection marker.
            if read_marker() != previous_marker:
                if previous_marker is None:
                    ssm.delete_parameter(Name=marker_name)
                else:
                    ssm.put_parameter(Name=marker_name, Type="String", Value=previous_marker, Overwrite=True)
            require(read_marker() == previous_marker, "Previous GitLab selection could not be restored")
            self.record("activation-restoration", {"status": "passed"})
            raise
        self.record("activation", {"status": "passed"})

    def run(self):
        with (self.work / "installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.receipt["scope"] = "hosting"
            self.discover()
            if self.args.dry_run:
                self.receipt["status"] = "dry_run"
            else:
                plan = self.plan_module()
                if self.args.plan_only:
                    self.receipt["status"] = "planned"
                    self.receipt["deferred_stages"] = ["host-bootstrap", "gitlab-origin", "gateway-routing", "product-reconciliation", "activation"]
                else:
                    self.apply_module(plan)
                    self.bootstrap_host()
                    self.route_gateway()
                    self.probe_public()
                    self.reconcile()
                    self.activate()
                    self.receipt["status"] = "complete"
            private_json(self.work / "gitlab-install.json", self.receipt)
            print(f"GitLab {self.receipt['status']}: {self.work / 'gitlab-install.json'}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", default="dev")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "us-east-1"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--work-dir")
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--validate-config", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        config = json.loads(args.config.read_text()) if args.config else {}
        static_preflight(config, args.env, args.region)
        if args.validate_config:
            print("GitLab static configuration and dependencies verified")
            return 0
        installer = Installer(args, config)
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt["status"] = "failed"
            installer.receipt["error_type"] = type(error).__name__
            private_json(installer.work / "gitlab-install.json", installer.receipt)
            if hasattr(error, "response"):
                private_json(installer.work / "provider-error.private.json", {"operation": getattr(error, "operation_name", None), "error": error.response.get("Error", {})})
        # Provider/command exceptions can contain credentials or response bodies.
        # Only our deliberately sanitized messages are suitable for the terminal.
        print(f"GitLab failed: {error if isinstance(error, InstallError) else type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
