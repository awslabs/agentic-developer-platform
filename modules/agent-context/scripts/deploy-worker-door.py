#!/usr/bin/env python3
"""Install the selected stored-content Door from one immutable image and plan.

This independent optional module owns its original worker-door backend. It
refuses adoption of a full agent-context installation and never opens worker
authority. Positive run mediation remains part of native worker qualification.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parents[3]
CONTEXT = ROOT / "modules/agent-context"
INFRA = CONTEXT / "worker-door/infra"
SPEC = importlib.util.spec_from_file_location("gitlab_installer", ROOT / "modules/source-control/gitlab/scripts/deploy-gitlab.py")
common = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(common)
BUILD_SPEC = importlib.util.spec_from_file_location("worker_door_build", CONTEXT / "scripts/worker_door_build.py")
build = importlib.util.module_from_spec(BUILD_SPEC)
BUILD_SPEC.loader.exec_module(build)
require, private_json, digest = common.require, common.private_json, common.digest
ROLES = {f'aws_iam_role.door["{name}"]': name for name in ("runtime", "bootstrap")}
POLICIES = {"aws_iam_role_policy.bootstrap": ("bootstrap", "exact-database-bootstrap"),
            "aws_iam_role_policy.runtime": ("runtime", "own-database-and-content")}
JOBS = {f"module.{name}.kubernetes_job_v1.this" for name in ("bootstrap", "migration")}
ADDRESSES = set(ROLES) | set(POLICIES) | JOBS | {
    "aws_s3_bucket.content", "aws_s3_bucket_public_access_block.content",
    "aws_s3_bucket_server_side_encryption_configuration.content", "aws_s3_bucket_policy.content",
    "kubernetes_namespace_v1.door", 'kubernetes_service_account_v1.door["runtime"]',
    'kubernetes_service_account_v1.door["bootstrap"]', "kubernetes_config_map_v1.identity",
    "kubernetes_config_map_v1.runtime", "kubernetes_network_policy_v1.door",
    "kubernetes_deployment_v1.door", "kubernetes_service_v1.door",
}


def verify_eks_binding(platform, live, *, account, region):
    get = common.state_output
    issuer = get(platform, "eks_oidc_issuer")
    require(isinstance(issuer, str) and bool(issuer), "Original Door OIDC issuer is missing")
    # The canonical platform output omits https://; EKS returns the full URL.
    # Normalize only that prefix, retaining exact issuer and provider identity.
    issuer = issuer.removeprefix("https://")
    require(live["arn"] == f"arn:aws:eks:{region}:{account}:cluster/{get(platform, 'eks_cluster_name')}"
            and live["endpoint"] == get(platform, "eks_cluster_endpoint")
            and live["identity"]["oidc"]["issuer"] == "https://" + issuer
            and get(platform, "eks_oidc_provider_arn") == f"arn:aws:iam::{account}:oidc-provider/{issuer}"
            and live["resourcesVpcConfig"]["vpcId"] == get(platform, "vpc_id"),
            "Door EKS target differs from original platform state")
    return issuer


def state_resources(state):
    result = {}
    for resource in state.get("resources", []):
        if resource.get("mode", "managed") != "managed":
            continue
        prefix = resource.get("module", "")
        prefix = prefix + "." if prefix else ""
        for item in resource.get("instances", []):
            require(not item.get("deposed"), "Resolve deposed Door resources before deployment")
            address = prefix + resource["type"] + "." + resource["name"]
            if "index_key" in item:
                address += "[" + json.dumps(item["index_key"]) + "]"
            require(address not in result, "Ambiguous original Door state")
            result[address] = item["attributes"]
    require(set(result) <= ADDRESSES, "Original Door state contains unrelated resources")
    return result


def provider_only_role_change(change):
    before, after = change.get("before") or {}, change.get("after") or {}
    return (before.get("tags_all") == after.get("tags_all") and bool(after.get("tags_all"))
            and {k: v for k, v in before.items() if k != "tags"} == {k: v for k, v in after.items() if k != "tags"}
            and not common.contains_unknown(change.get("after_unknown")))


def plan_contract(document, variables):
    require(document.get("complete") is True and document.get("errored") is False and not document.get("deferred_changes"),
            "Door plan is incomplete, deferred or errored")
    require(all(check.get("status") == "pass" for check in document.get("checks", [])), "Door plan has unresolved checks")
    rows = [row for row in document.get("resource_changes", []) if row.get("mode", "managed") == "managed"]
    require(len(rows) == len(ADDRESSES) and {row["address"] for row in rows} == ADDRESSES,
            "Door plan must contain exactly the selected eighteen managed resources")
    name = f"adp-{variables['environment']}-worker-door"
    iam, changes = [], []
    for row in rows:
        address, change = row["address"], row["change"]
        actions, after = change["actions"], change.get("after") or {}
        accepted = actions in (["create"], ["update"], ["no-op"])
        require(accepted or address in JOBS and actions in (["delete", "create"], ["create", "delete"]),
                "Door plan deletes or replaces a retained resource: " + address)
        if address in ROLES or address in POLICIES:
            role = name + "-" + (ROLES[address] if address in ROLES else POLICIES[address][0])
            field = "assume_role_policy" if address in ROLES else "policy"
            require(not any(common.contains_unknown((change.get("after_unknown") or {}).get(k)) for k in ("name", "role", field, "tags")),
                    "Door IAM policy or binding remains unknown")
            require(after.get("name") == (role if address in ROLES else POLICIES[address][1])
                    and (address in ROLES or after.get("role") == role), "Door IAM role binding changed")
            policy = json.loads(after[field])
            require(isinstance(policy, dict) and policy.get("Version") == "2012-10-17" and policy.get("Statement"),
                    "Door IAM policy is not materialized")
            mutation = actions != ["no-op"] and not (address in ROLES and actions == ["update"] and provider_only_role_change(change))
            iam.append({"address": address, "id": role if address in ROLES else role + ":" + after["name"],
                        "role_name": role, "role_arn": f"arn:aws:iam::{variables['account_id']}:role/{role}",
                        "policy_name": None if address in ROLES else after["name"], "policy": policy,
                        "tags": after.get("tags", {}), "actions": actions, "api_mutation": mutation})
            if mutation:
                # Materialize the exact bootstrap-policy update for coordinator review.
                # A subsequent --require-no-iam-changes run must see these already
                # provisioned and refresh them to no-op before infrastructure apply.
                require(actions == ["create"] or address == "aws_iam_role_policy.bootstrap" and actions == ["update"],
                        "Existing Door IAM changed; review through its scoped coordinator before applying")
                changes.append({"action": "iam:CreateRole" if address in ROLES else "iam:PutRolePolicy",
                                "resource": iam[-1]["role_arn"]})
                if address in ROLES and after.get("tags"):
                    changes[-1]["tags"] = after["tags"]
                    changes.append({"action": "iam:TagRole", "resource": iam[-1]["role_arn"], "tags": after["tags"]})
        if address == "aws_s3_bucket.content":
            require(after.get("bucket") == name + "-" + variables["account_id"] and after.get("force_destroy") is False,
                    "Door storage ownership or data protection changed")
        if address == "kubernetes_deployment_v1.door" or address in JOBS:
            containers = after["spec"][0]["template"][0]["spec"][0]["container"]
            require(len(containers) == 1 and containers[0]["image"] == variables["image"], "Door workload uses another image")
    return {"resources": iam, "checks": changes, "pass_role": []}


class Installer(common.Installer):
    def __init__(self, args, config):
        import boto3
        super().__init__(args, config)
        profile = os.environ["AWS_PROFILE"]
        self.session = boto3.Session(profile_name=profile, region_name=args.region)
        for key in list(self.process_env):
            if key.startswith(("TF_VAR_", "TF_CLI_ARGS", "AWS_ENDPOINT_URL")) or key in {
                "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_WEB_IDENTITY_TOKEN_FILE", "TF_DATA_DIR", "TF_WORKSPACE"}:
                self.process_env.pop(key)
        self.process_env.update(AWS_PROFILE=profile, AWS_DEFAULT_PROFILE=profile, TF_WORKSPACE="default")

    def client(self, name):
        from botocore.config import Config
        return self.session.client(name, config=Config(ignore_configured_endpoint_urls=True))

    def record(self, stage, result):
        self.receipt["stages"][stage] = result
        private_json(self.work / "worker-door-install.json", self.receipt)
        print(f"Worker Door: {stage} {result.get('status', 'complete')}", flush=True)

    def kubectl(self, args, **kwargs):
        return self.command(["kubectl", "--kubeconfig", self.work / "kubeconfig", "--request-timeout=45s", *args], **kwargs)

    def identity(self):
        caller = self.client("sts").get_caller_identity()
        require(caller["Account"] == self.args.account, "Door AWS identity differs from the selected account")
        match = re.fullmatch(rf"arn:aws:sts::{self.args.account}:assumed-role/([^/]+)/[^/]+", caller["Arn"])
        require(match, "Door installer requires the existing assumed operator role")
        return self.client("iam").get_role(RoleName=match[1])["Role"]["Arn"]

    def verify_image(self):
        expected = f"{self.account}.dkr.ecr.{self.args.region}.amazonaws.com/adp-{self.args.env}-agent-context-context-mcp"
        require(re.fullmatch(re.escape(expected) + r"@sha256:[0-9a-f]{64}", self.args.image), "Door image is outside the selected target repository")
        images = self.client("ecr").describe_images(repositoryName=expected.rsplit("/", 1)[1],
                    imageIds=[{"imageDigest": self.args.image.split("@", 1)[1]}])["imageDetails"]
        require(len(images) == 1 and self.source in images[0].get("imageTags", []), "Door image lacks this exact source revision binding")

    def discover(self):
        self.account, self.principal = self.args.account, self.identity()
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=ROOT, label="source").strip()
        self.receipt.update(account_id=self.account, principal_arn=self.principal, source_sha=self.source,
                            authority_activation=False, mode="stored-content")
        inputs = ["modules/agent-context/worker-door", "modules/agent-context/scripts/deploy-worker-door.py",
                  "modules/agent-context/scripts/worker_door_build.py",
                  "modules/agent-context/door", "modules/agent-context/alembic", "modules/agent-context/personal_context",
                  "modules/agent-context/images/context-mcp", "libs/python/adp-common", "codebuild/bs-agent-context-image.yml",
                  "modules/source-control/gitlab/scripts/deploy-gitlab.py"]
        require(not self.command(["git", "status", "--porcelain", "--untracked-files=all", "--", *inputs], cwd=ROOT, label="source-status").strip(),
                "Commit the selected Door source before deployment")
        self.verify_image()
        self.states = {"platform": self.read_state(f"{self.args.env}/platform/terraform.tfstate", "platform"),
                       "gateway": self.read_state(f"{self.args.env}/modules/gateway/terraform.tfstate", "gateway")}
        for index, key in enumerate((f"{self.args.env}/modules/agent-context/terraform.tfstate", f"{self.args.env}/agent-context/terraform.tfstate")):
            label = "context-image-build" if index == 0 else "legacy-agent-context"
            full = self.read_state(key, label, optional=True)
            owned = build.resources(full)
            if owned:
                require(index == 0, "Legacy agent-context ownership requires reconciliation")
                binding = build.role_binding(self.states["platform"])
                build.verify_role(self.client("iam"), binding)
                build.verify_resources(self.client, full, account=self.account, region=self.args.region,
                                       environment=self.args.env, role_arn=binding["role"]["arn"])
                self.states[label] = full
        self.existing = self.read_state(f"{self.args.env}/modules/worker-door/terraform.tfstate", "worker-door", optional=True)
        self.owned = state_resources(self.existing)
        platform, gateway = self.states["platform"], self.states["gateway"]
        databases = [item["attributes"] for resource in gateway.get("resources", [])
                     if resource.get("mode", "managed") == "managed" and resource.get("module") == "module.rds"
                     and resource.get("type") == "aws_db_instance" and resource.get("name") == "main"
                     for item in resource.get("instances", [])]
        require(len(databases) == 1, "Original gateway state must own exactly one RDS instance")
        database = databases[0]
        self.database_binding = {key: database[key] for key in ("identifier", "arn", "resource_id", "address", "username")}
        self.database_binding["master_secret_arn"] = common.state_output(gateway, "rds_master_user_secret_arn")
        live_db = self.client("rds").describe_db_instances(DBInstanceIdentifier=database["identifier"])["DBInstances"]
        require(len(live_db) == 1 and live_db[0]["DBInstanceArn"] == database["arn"]
                and live_db[0]["DbiResourceId"] == database["resource_id"]
                and live_db[0]["Endpoint"]["Address"] == database["address"]
                and live_db[0]["MasterUsername"] == database["username"]
                and live_db[0].get("MasterUserSecret", {}).get("SecretArn") == self.database_binding["master_secret_arn"]
                and live_db[0]["IAMDatabaseAuthenticationEnabled"] is True, "Live Door RDS identity differs from its original owner state")
        get = common.state_output
        self.cluster = get(platform, "eks_cluster_name")
        live = self.client("eks").describe_cluster(name=self.cluster)["cluster"]
        issuer = verify_eks_binding(platform, live, account=self.account, region=self.args.region)
        self.command(["aws", "eks", "update-kubeconfig", "--name", self.cluster, "--region", self.args.region,
                      "--kubeconfig", self.work / "kubeconfig"], label="kubeconfig")
        source = json.loads(self.kubectl(["get", "configmap", "adp-control-verification-keys", "-n", "adp-agents", "-o", "json"], label="public-keys"))
        keys = source["data"]["keys.json"]
        parsed = json.loads(keys)
        require(isinstance(parsed, dict) and bool(parsed), "Prepare worker public verification keys before selecting Door")
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        require(all(isinstance(key, str) and isinstance(load_pem_public_key(value.encode()), Ed25519PublicKey)
                    for key, value in parsed.items()), "Door verification keyring is invalid")
        self.key_uid = source["metadata"]["uid"]
        self.variables = {"account_id": self.account, "environment": self.args.env, "aws_region": self.args.region,
            "cluster_name": self.cluster, "cluster_endpoint": live["endpoint"], "cluster_ca": live["certificateAuthority"]["data"],
            "oidc_issuer": issuer, "oidc_provider_arn": get(platform, "eks_oidc_provider_arn"),
            "rds_host": database["address"], "rds_resource_id": database["resource_id"],
            "rds_master_username": database["username"], "verification_keys": keys, "image": self.args.image}
        require(all(isinstance(value, str) and value for value in self.variables.values()), "Original Door dependencies are incomplete")
        require(re.fullmatch(r"db-[A-Z0-9]+", self.variables["rds_resource_id"]), "Original RDS resource identity is unavailable")
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", self.variables["rds_master_username"]),
                "Original RDS master username is invalid")
        self.backend = {"bucket": self.bucket, "key": f"{self.args.env}/modules/worker-door/terraform.tfstate",
                        "region": self.args.region, "encrypt": True, "dynamodb_table": "adp-terraform-locks"}
        private_json(self.work / "worker-door.tfvars.json", self.variables)
        private_json(self.work / "backend.json", self.backend)
        self.process_env["TF_DATA_DIR"] = str(self.work / "terraform-data")
        self.verify_namespace()
        self.verify_storage()
        self.record("preflight", {"status": "passed", "new_module": not bool(self.existing)})

    def verify_namespace(self):
        raw = self.kubectl(["get", "namespace", "agent-context", "--ignore-not-found", "-o", "json"], label="namespace-ownership")
        namespace = json.loads(raw) if raw.strip() else None
        before = self.owned.get("kubernetes_namespace_v1.door")
        require((namespace is None and before is None) or (namespace is not None and before is not None
                and namespace["metadata"]["uid"] == before["metadata"][0]["uid"]
                and namespace["metadata"].get("labels", {}).get("adp.dev/owner") == f"adp-{self.args.env}-worker-door"),
                "Door namespace exists outside its original state or changed ownership")

    def verify_storage(self, *, ready=False):
        from botocore.exceptions import ClientError
        bucket = f"adp-{self.args.env}-worker-door-{self.account}"
        before = self.owned.get("aws_s3_bucket.content")
        s3 = self.client("s3")
        try:
            s3.head_bucket(Bucket=bucket, ExpectedBucketOwner=self.account)
        except ClientError as error:
            if error.response["Error"]["Code"] not in {"404", "NoSuchBucket", "NotFound"}:
                raise
            require(before is None and not ready, "Owned Door storage disappeared")
            return
        require(before and before.get("bucket") == bucket, "Door content bucket exists outside its original state")
        actual = s3.get_bucket_tagging(Bucket=bucket, ExpectedBucketOwner=self.account)["TagSet"]
        require({tag["Key"]: tag["Value"] for tag in actual} == before.get("tags_all"), "Door content ownership tags changed")
        policy = self.owned.get("aws_s3_bucket_policy.content")
        try:
            current = s3.get_bucket_policy(Bucket=bucket, ExpectedBucketOwner=self.account)["Policy"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchBucketPolicy":
                raise
            require(policy is None and not ready, "Owned Door content policy disappeared")
        else:
            require(policy and json.loads(current) == json.loads(policy["policy"]), "Door content policy exists outside its original state or changed")
        if ready:
            block = s3.get_public_access_block(Bucket=bucket, ExpectedBucketOwner=self.account)["PublicAccessBlockConfiguration"]
            require(all(block.get(key) is True for key in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")),
                    "Door public access protections are incomplete")
            rules = s3.get_bucket_encryption(Bucket=bucket, ExpectedBucketOwner=self.account)["ServerSideEncryptionConfiguration"]["Rules"]
            require(len(rules) == 1 and rules[0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256", "Door content encryption differs")

    def verify_dependencies(self):
        require(self.identity() == self.principal, "Door operator identity changed")
        database = self.database_binding
        live = self.client("rds").describe_db_instances(DBInstanceIdentifier=database["identifier"])["DBInstances"]
        require(len(live) == 1 and live[0]["DBInstanceArn"] == database["arn"]
                and live[0]["DbiResourceId"] == database["resource_id"] and live[0]["Endpoint"]["Address"] == database["address"]
                and live[0]["MasterUsername"] == database["username"]
                and live[0].get("MasterUserSecret", {}).get("SecretArn") == database["master_secret_arn"]
                and live[0]["IAMDatabaseAuthenticationEnabled"] is True, "Door RDS instance changed after discovery")
        for name in self.states:
            before = self.receipt[name + "_state"]
            raw = self.client("s3").get_object(Bucket=self.bucket, Key=before["key"], ExpectedBucketOwner=self.account)["Body"].read()
            require(hashlib.sha256(raw).hexdigest() == before["sha256"], "Original Door dependency state changed: " + name)
        if "context-image-build" in self.states:
            binding = build.role_binding(self.states["platform"])
            build.verify_role(self.client("iam"), binding)
            build.verify_resources(self.client, self.states["context-image-build"], account=self.account,
                                   region=self.args.region, environment=self.args.env, role_arn=binding["role"]["arn"])
        source = json.loads(self.kubectl(["get", "configmap", "adp-control-verification-keys", "-n", "adp-agents", "-o", "json"], label="public-keys-recheck"))
        require(source["metadata"]["uid"] == self.key_uid and source["data"]["keys.json"] == self.variables["verification_keys"],
                "Worker public verification keys changed after planning")

    def plan(self):
        backend = self.work / "backend.tfvars"
        backend.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in self.backend.items()) + "\n")
        self.terraform(INFRA, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "door-init")
        saved = self.work / "worker-door.tfplan"
        self.terraform(INFRA, ["plan", "-input=false", f"-var-file={self.work / 'worker-door.tfvars.json'}", f"-out={saved}"], "door-plan")
        document = json.loads(self.terraform(INFRA, ["show", "-json", saved], "door-plan-json"))
        private_json(self.work / "worker-door.plan.json", document)
        self.contract = plan_contract(document, self.variables)
        self.plan_sha = digest(saved)
        private_json(self.work / "iam-prerequisites.json", {"account_id": self.account, "region": self.args.region,
            "environment": self.args.env, "principal_arn": self.principal, "backend": self.backend, "source_sha": self.source,
            "plan": str(saved), "plan_sha256": self.plan_sha, **self.contract})
        self.record("plan", {"status": "passed", "sha256": self.plan_sha})
        return saved

    def live_iam(self, row):
        iam = self.client("iam")
        if row["address"] in ROLES:
            role = iam.get_role(RoleName=row["role_name"])["Role"]
            actual = role["AssumeRolePolicyDocument"]
            tags = {item["Key"]: item["Value"] for item in iam.list_role_tags(RoleName=row["role_name"])["Tags"]}
            require(role["Arn"] == row["role_arn"] and tags == row["tags"], "Door role identity or tags differ")
            require(not role.get("PermissionsBoundary"), "Door prerequisite carries an unreviewed boundary")
            require(not iam.list_attached_role_policies(RoleName=row["role_name"])["AttachedPolicies"], "Door role has unrelated policy attachments")
            expected_policy = "exact-database-bootstrap" if row["address"] == 'aws_iam_role.door["bootstrap"]' else "own-database-and-content"
            require(set(iam.list_role_policies(RoleName=row["role_name"])["PolicyNames"]) <= {expected_policy}, "Door role has unrelated inline policies")
        else:
            actual = iam.get_role_policy(RoleName=row["role_name"], PolicyName=row["policy_name"])["PolicyDocument"]
        require(actual == row["policy"], "Door live IAM document differs from its canonical plan")

    def import_selected(self):
        manifest = json.loads(Path(self.args.iam_import_manifest).read_text())
        expected = {"schema_version": 1, "account_id": self.account, "region": self.args.region,
                    "environment": self.args.env, "principal_arn": self.principal, "backend": self.backend}
        require(isinstance(manifest, dict) and set(manifest) == set(expected) | {"imports"}
                and all(manifest.get(key) == value for key, value in expected.items()), "Door import target binding differs")
        candidates = {row["address"]: row for row in self.contract["resources"] if row["actions"] == ["create"]}
        rows = manifest["imports"]
        require(isinstance(rows, list) and 0 < len(rows) <= len(candidates), "Door import selection is empty")
        selected = []
        for row in rows:
            require(isinstance(row, dict) and row.get("address") in candidates and row == candidates[row["address"]],
                    "Door import does not match its exact canonical prerequisite")
            require(row["address"] not in selected, "Duplicate Door import")
            self.live_iam(row)
            selected.append(row["address"])
        self.verify_dependencies()
        for name in ("worker-door.tfplan", "worker-door.plan.json", "iam-prerequisites.json"):
            target = self.work / ("before-import-" + name)
            require(not target.exists(), "Previous Door import attempt needs reconciliation")
            shutil.copyfile(self.work / name, target)
        for row in sorted(rows, key=lambda row: row["address"] not in ROLES):
            self.terraform(INFRA, ["import", "-input=false", f"-var-file={self.work / 'worker-door.tfvars.json'}", row["address"], row["id"]], "door-import")
        self.record("import", {"status": "passed", "addresses": selected})
        return selected

    def apply(self, saved):
        from botocore.exceptions import ClientError
        self.verify_dependencies()
        self.verify_namespace()
        self.verify_storage()
        self.verify_image()
        raw = self.kubectl(["get", "configmap", "amazon-vpc-cni", "-n", "kube-system", "--ignore-not-found", "-o", "json"], label="network-controller")
        network = json.loads(raw) if raw.strip() else {}
        require(network.get("data", {}).get("enable-network-policy-controller") == "true",
                "Prepare network enforcement with python3 modules/agent-context/scripts/prepare-worker-network.py "
                "--account <confirmed-account> --env <environment> --region <region> --work-dir <private-directory> --plan-only; "
                "review its live policy inventory before the canonical preparation apply")
        require(digest(saved) == self.plan_sha, "Door saved plan changed after review")
        if self.args.require_no_iam_changes:
            require(not self.contract["checks"], "Door plan still mutates IAM")
        for row in self.contract["resources"]:
            if row["actions"] == ["create"]:
                try:
                    self.live_iam(row)
                except ClientError as error:
                    if error.response["Error"]["Code"] != "NoSuchEntity":
                        raise
                else:
                    raise common.InstallError("Door IAM exists outside state; import its reviewed exact document first")
            else:
                self.live_iam(row)
        checks = []
        for check in self.contract["checks"]:
            now = datetime.now(timezone.utc).isoformat()
            context = [{"ContextKeyName": "aws:CurrentTime", "ContextKeyValues": [now], "ContextKeyType": "date"}]
            if check.get("tags"):
                context += [{"ContextKeyName": "aws:TagKeys", "ContextKeyValues": sorted(check["tags"]), "ContextKeyType": "stringList"}]
                context += [{"ContextKeyName": "aws:RequestTag/" + key, "ContextKeyValues": [value], "ContextKeyType": "string"}
                            for key, value in sorted(check["tags"].items())]
            results = self.client("iam").simulate_principal_policy(PolicySourceArn=self.principal,
                ActionNames=[check["action"]], ResourceArns=[check["resource"]],
                ContextEntries=context)["EvaluationResults"]
            checks.append({**check, "allowed": bool(results) and all(row["EvalDecision"] == "allowed" for row in results)})
        private_json(self.work / "iam-access-check.json", {"checks": checks})
        require(all(check["allowed"] for check in checks), "Door IAM prerequisites are not ready")
        self.terraform(INFRA, ["apply", "-input=false", "-auto-approve", saved], "door-apply")
        after = json.loads(self.terraform(INFRA, ["state", "pull"], "door-state-after"))
        private_json(self.work / "worker-door-state-after.json", after)
        require(set(state_resources(after)) == ADDRESSES and (not self.existing or after["lineage"] == self.existing["lineage"]),
                "Door original state is incomplete or changed lineage")
        self.owned = state_resources(after)
        self.verify_namespace()
        self.verify_storage(ready=True)
        self.verify_dependencies()
        for row in self.contract["resources"]:
            self.live_iam(row)
        health = json.loads(self.kubectl(["exec", "deployment/context-mcp", "-n", "agent-context", "--", "python", "-c",
            "import json,urllib.request; print(json.dumps({p:json.load(urllib.request.urlopen('http://127.0.0.1:5100'+p,timeout=5)) for p in ('/health','/ready')}))"], label="door-health"))
        require(health.get("/health", {}).get("status") == "ok" and health.get("/ready", {}).get("status") == "ready",
                "Door liveness or real ACL-schema readiness failed")
        pods = json.loads(self.kubectl(["get", "pods", "-n", "agent-context", "-l", "app.kubernetes.io/name=context-mcp", "-o", "json"], label="door-pods"))["items"]
        require(pods and all(len(pod["status"].get("containerStatuses", [])) == 1
                and pod["status"]["containerStatuses"][0].get("ready")
                and pod["status"]["containerStatuses"][0].get("imageID", "").endswith(self.args.image.split("@", 1)[1]) for pod in pods),
                "Door running image does not match its reviewed digest")
        outputs = json.loads(self.terraform(INFRA, ["output", "-json"], "door-outputs"))
        private_json(self.work / "configuration.json", outputs["configuration"]["value"])
        self.record("apply", {"status": "passed", "health": health, "state_lineage": after["lineage"], "state_serial": after["serial"]})

    def run(self):
        with (self.work / "installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.discover()
            saved = self.plan()
            if self.args.iam_import_manifest:
                selected = self.import_selected()
                saved = self.plan()
                require(not any(row["api_mutation"] for row in self.contract["resources"] if row["address"] in selected),
                        "Fresh Door plan still mutates imported IAM")
                self.verify_dependencies()
            if self.args.import_only:
                self.receipt["status"] = "imported"
            elif self.args.plan_only:
                self.receipt["status"] = "planned"
            else:
                self.apply(saved)
                self.receipt["status"] = "ready"
                self.receipt["native_worker_qualification"] = "not_performed"
            private_json(self.work / "worker-door-install.json", self.receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", default="dev")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--image", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--iam-import-manifest")
    parser.add_argument("--require-no-iam-changes", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument("--import-only", action="store_true")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        work = Path(args.work_dir).resolve()
        require(not work.exists() or work.is_dir() and not any(work.iterdir()), "Use a fresh private work directory; preserve prior operation evidence")
        require(bool(os.environ.get("AWS_PROFILE")), "Select the confirmed target using AWS_PROFILE")
        require(re.fullmatch(r"[0-9]{12}", args.account), "Invalid target account")
        require(re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.env), "Invalid environment")
        require(re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", args.region), "Invalid region")
        require(not args.import_only or args.iam_import_manifest, "Import-only requires a reviewed selection")
        require(not args.plan_only or not args.iam_import_manifest, "Plan-only cannot import state")
        for tool in ("aws", "terraform", "kubectl", "git"):
            require(shutil.which(tool), "Door installer requires " + tool)
        installer = Installer(args, {})
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt.update(status="failed", error_type=type(error).__name__)
            private_json(installer.work / "worker-door-install.json", installer.receipt)
        print(f"Worker Door failed: {error if isinstance(error, common.InstallError) else type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
