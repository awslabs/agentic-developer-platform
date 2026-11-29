#!/usr/bin/env python3
"""Prepare optional GitLab Product agents in their original Terraform backend.

The saved plan owns only the automation registry and four existing-role policies.
The full installer consumes the generated gateway/webhook inputs, completes
protected workers, then invokes the internal runtime activation stage. This
helper never changes worker authority/admission or starts a flow or agent.
An enrolled runtime can refresh native credential readers without infrastructure
apply, worker reinstallation or an explicit provider reconciliation pass. Its
reconciler follows the verified deployed Gateway image during this maintenance.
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

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("gitlab_installer", HERE / "deploy-gitlab.py")
gitlab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gitlab)
ROOT, MODULE = gitlab.ROOT, gitlab.MODULE
require, private_json, digest = gitlab.require, gitlab.private_json, gitlab.digest
POLICIES = {
    "aws_iam_role_policy.reconciler": "home_reconciler_role_name",
    'aws_iam_role_policy.reader["gateway"]': "gateway_role_name",
    'aws_iam_role_policy.reader["engine"]': "flow_engine_role_name",
    "aws_iam_role_policy.webhook": "webhook_role_name",
}
ADDRESSES = set(POLICIES) | {"aws_dynamodb_table.repositories", "aws_dynamodb_resource_policy.repositories"}


def owned(state, kind, name, module=None):
    values = [i["attributes"] for r in state.get("resources", [])
              if r.get("mode", "managed") == "managed" and r.get("type") == kind
              and r.get("name") == name and r.get("module") == module
              for i in r.get("instances", [])]
    require(len(values) == 1, f"Original state must own exactly one {kind}.{name}")
    return values[0]


def role_name(arn, account):
    require(isinstance(arn, str) and re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+", arn),
            "Role does not belong to the selected account")
    return arn.rsplit("/", 1)[-1]


def plan_contract(document, variables):
    """Materialize exact policy JSON and refuse unrelated or destructive plans."""
    require(document.get("complete") is True and document.get("errored") is False
            and not document.get("deferred_changes"), "Automation plan is incomplete, deferred or errored")
    require(all(check.get("status") == "pass" for check in document.get("checks", [])),
            "Automation plan has an unresolved or failed check")
    addresses = [item["address"] for item in document.get("resource_changes", []) if item.get("mode", "managed") == "managed"]
    require(len(addresses) == len(ADDRESSES) and set(addresses) == ADDRESSES,
            "Automation plan must include exactly six owned managed resources")
    rows, checks, imports = [], [], []
    for item in document.get("resource_changes", []):
        if item.get("mode", "managed") != "managed":
            continue
        address, change = item["address"], item["change"]
        require(address in ADDRESSES, f"Automation plan contains unrelated resource {address}")
        require(change["actions"] in (["no-op"], ["create"], ["update"]),
                f"Automation refuses deletion/replacement of {address}")
        if address not in POLICIES:
            after = change.get("after") or {}
            name = f"adp-{variables['environment']}-gitlab-automation"
            if address == "aws_dynamodb_table.repositories":
                require(after.get("name") == name and after.get("hash_key") == "id"
                        and after.get("deletion_protection_enabled") is True,
                        "Automation registry identity or deletion protection changed")
            else:
                require(after.get("resource_arn") == f"arn:aws:dynamodb:{variables['aws_region']}:{variables['account_id']}:table/{name}"
                        or gitlab.contains_unknown((change.get("after_unknown") or {}).get("resource_arn")),
                        "Automation registry resource policy targets another table")
            continue
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        expected_role = variables[POLICIES[address]]
        expected_name = f"adp-{variables['environment']}-gitlab-automation"
        require(after.get("role") == expected_role and after.get("name") == expected_name
                and not any(gitlab.contains_unknown(unknown.get(k)) for k in ("role", "name", "policy")),
                f"Automation policy binding is unknown or changed: {address}")
        try:
            policy = json.loads(after["policy"])
        except (KeyError, ValueError, TypeError):
            raise gitlab.InstallError(f"Automation policy JSON is not materialized: {address}") from None
        require(isinstance(policy, dict) and policy.get("Version") == "2012-10-17"
                and isinstance(policy.get("Statement"), list) and bool(policy["Statement"]),
                f"Invalid materialized policy: {address}")
        row = {"address": address, "role_name": expected_role, "policy_name": expected_name,
               "role_arn": variables["role_arns"][POLICIES[address]], "actions": change["actions"], "policy": policy}
        rows.append(row)
        if change["actions"] != ["no-op"]:
            check = {"action": "iam:PutRolePolicy", "resource": row["role_arn"]}
            if check not in checks:
                checks.append(check)
        if change["actions"] == ["create"]:
            imports.append({"address": address, "id": expected_role + ":" + expected_name})
    require({row["address"] for row in rows} == set(POLICIES), "Automation plan must include all four exact role policies")
    return {"policies": rows, "checks": checks, "imports": imports, "pass_role": []}


def configuration(variables, *, legacy_webhook_secret_enabled=False):
    """No rollout assertions or credentials may enter the generated fragments."""
    table = f"adp-{variables['environment']}-gitlab-automation"
    roles = variables["role_arns"]
    readers = sorted(roles[key] for key in ("gateway_role_name", "home_reconciler_role_name", "flow_engine_role_name"))
    return {
        "gateway_configuration": {"gitlab_automation_table": table},
        "webhook_configuration": {"gitlab_automation_table": table, "gitlab_automation_instance": variables["gitlab_instance"],
                                  "gitlab_webhook_enabled": True,
                                  "gitlab_legacy_webhook_secret_enabled": legacy_webhook_secret_enabled},
        "runtime_config_map": {
            "FEATURE_GITLAB_ENABLED": "true", "ADP_GITLAB_AUTOMATION_TABLE": table,
            "ADP_GITLAB_AUTOMATION_INSTANCE": variables["gitlab_instance"],
            "ADP_GITLAB_AUTOMATION_WEBHOOK_URL": variables["webhook_url"],
            "ADP_GITLAB_AUTOMATION_PRODUCER_ROLE": roles["webhook_role_name"],
            "ADP_GITLAB_AUTOMATION_WRITER_ROLE": roles["home_reconciler_role_name"],
            "ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS": json.dumps(readers, separators=(",", ":")),
            "ADP_GITLAB_NATIVE_CREDENTIAL_READERS": json.dumps(
                sorted(roles[key] for key in ("gateway_role_name", "home_reconciler_role_name")), separators=(",", ":")
            ),
        },
    }


def legacy_webhook_selected(state):
    """Native setup must not retire an existing shared-token consumer."""
    for resource in state.get("resources", []):
        if resource.get("mode", "managed") != "managed" or resource.get("module"):
            continue
        if resource.get("type") == "aws_secretsmanager_secret" and resource.get("name") == "gitlab_webhook_secret" and resource.get("instances"):
            return True
        if resource.get("type") == "aws_lambda_function" and resource.get("name") == "gitlab_webhook":
            for instance in resource.get("instances", []):
                env = (instance["attributes"].get("environment") or [{}])[0].get("variables", {})
                if any(env.get(key) == "true" for key in ("ADP_GITLAB_MODEL_POLICY_ENABLED", "ADP_GITLAB_PROJECT_REGISTRY_ENABLED")):
                    return True
    return False


def runtime_data(previous, expected):
    require(previous.get("metadata", {}).get("name") == "adp-gitlab-runtime"
            and previous["metadata"].get("namespace") == "adp-gateway"
            and previous["metadata"].get("labels", {}).get("app.kubernetes.io/part-of") == "adp-gitlab"
            and previous.get("data", {}).get("FEATURE_GITLAB_ENABLED") == "true",
            "Complete canonical GitLab hosting before agent activation")
    data = previous["data"]
    require(all(data.get(key) in (None, "", value) for key, value in expected.items()),
            "Existing GitLab automation runtime belongs to different bindings")
    return {**data, **expected}


def verify_worker(record, job, *, account, region, environment, source, lineage):
    require(all(record.get(key) == value for key, value in {
        "account": account, "region": region, "environment": environment,
        "source_sha": source, "state_lineage": lineage}.items()),
        "GitLab activation requires this canonical worker installation")
    require(record.get("phase") in ("ready", "maintenance"), "Complete protected worker readiness before GitLab activation")
    meta = job.get("metadata", {})
    require(meta.get("uid") == record.get("scaledjob_uid") and meta.get("name") == "agent-scaledjob"
            and meta.get("namespace") == "adp-agents", "Protected worker identity changed")
    spec = job.get("spec", {}).get("jobTargetRef", {}).get("template", {}).get("spec", {})
    require(spec.get("serviceAccountName") == "agent-authority-worker-sa", "Protected worker service account differs")
    workers = [c for c in spec.get("containers", []) if c.get("name") == "agent-worker"]
    require(len(workers) == 1 and workers[0].get("image") == record.get("worker_image"),
            "Protected worker image differs from its completed installation")
    paused = {k: v for k, v in meta.get("annotations", {}).items() if k.startswith("autoscaling.keda.sh/paused")}
    maintenance = record["phase"] == "maintenance"
    require(paused == ({"autoscaling.keda.sh/paused": "true"} if maintenance else {}), "Worker maintenance intent changed")
    require(maintenance or any(c.get("type") == "Ready" and c.get("status") == "True" for c in job.get("status", {}).get("conditions", [])),
            "Protected workers are not ready")
    return record["phase"]


PREPARATION_CONFIG = "adp-gitlab-credential-preparation"
PREPARATION_KEYS = ("ADP_GITLAB_AUTOMATION_WRITER_ROLE", "ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS", "ADP_GITLAB_NATIVE_CREDENTIAL_READERS")
PREPARATION_SOURCE = ("home_worker", "automation_worker", "automation_credentials", "integration_credentials", "integration_routes")
NATIVE_READERS_KEY = "ADP_GITLAB_NATIVE_CREDENTIAL_READERS"
NATIVE_READERS_MARKER = "adp.io/gitlab-native-credentials"


def preparation_manifest(variables, lineage):
    """Only the owning reconciler receives inert credential-store configuration."""
    require(isinstance(lineage, str) and bool(lineage), "Credential preparation requires the original automation state")
    runtime = configuration(variables)["runtime_config_map"]
    return {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": PREPARATION_CONFIG, "namespace": "adp-gateway",
                     "labels": {"app.kubernetes.io/part-of": "adp-gitlab", "adp.io/purpose": "credential-preparation"},
                     "annotations": {"adp.io/automation-state-lineage": lineage,
                                     "adp.io/owner-role": variables["role_arns"]["home_reconciler_role_name"]}},
        "data": {key: runtime[key] for key in PREPARATION_KEYS},
    }



def selected_imports(contract, manifest, *, account, region, environment, backend, principal):
    """Bind an explicitly selected subset to this fresh plan and original backend."""
    candidates = {row["address"]: row for row in contract["policies"] if row["actions"] == ["create"]}
    require(candidates, "No missing automation IAM prerequisites need import")
    if manifest is None:
        return candidates
    expected = {"schema_version": 1, "account_id": account, "region": region,
                "environment": environment, "backend": backend, "principal_arn": principal}
    require(isinstance(manifest, dict) and set(manifest) == set(expected) | {"imports"}
            and all(manifest.get(key) == value for key, value in expected.items()),
            "IAM import manifest does not match the selected target, operator and original backend")
    rows = manifest["imports"]
    require(isinstance(rows, list) and 0 < len(rows) <= len(candidates), "IAM import selection is empty or invalid")
    identifiers = {row["address"]: row["id"] for row in contract["imports"]}
    selected = {}
    for row in rows:
        require(isinstance(row, dict) and set(row) == {"address", "id", "role_arn", "policy"},
                "IAM import entry must bind an exact address, ID, role ARN and policy")
        address = row["address"]
        require(isinstance(address, str) and address in candidates and address not in selected,
                "IAM import address is duplicated or absent from fresh create actions")
        candidate = candidates[address]
        require(row["id"] == identifiers[address] and row["role_arn"] == candidate["role_arn"]
                and row["policy"] == candidate["policy"], "IAM import manifest differs from the canonical planned policy")
        selected[address] = candidate
    return selected


class AutomationInstaller(gitlab.Installer):
    def record(self, stage, result):
        self.receipt["stages"][stage] = result
        private_json(self.work / "gitlab-automation-install.json", self.receipt)
        print(f"GitLab automation: {stage} {result.get('status', 'complete')}", flush=True)

    def identity(self):
        caller = self.client("sts").get_caller_identity()
        require(caller["Account"] == self.args.account, "Automation AWS account differs from the selected target")
        match = re.fullmatch(rf"arn:aws:sts::{self.args.account}:assumed-role/([^/]+)/[^/]+", caller["Arn"])
        require(match, "Automation installation requires an assumed operator role")
        return self.client("iam").get_role(RoleName=match[1])["Role"]["Arn"]

    def read_hosting_selection(self):
        """A missing newer marker is not a disabled older enrolled runtime."""
        from botocore.exceptions import ClientError
        parameter = f"/adp/{self.args.env}/gitlab/enabled"
        try:
            selected = self.client("ssm").get_parameter(Name=parameter)["Parameter"]["Value"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "ParameterNotFound":
                raise
            require(getattr(self.args, "refresh_native_credentials", False)
                    and self.existing.get("lineage") and self.states["gitlab"].get("lineage"),
                    "Complete canonical GitLab hosting and SSO before automation; only an original enrolled runtime may refresh without its newer selection marker")
            return {"parameter": parameter, "value": None, "basis": "original_enrollment"}
        require(selected == "true", "Complete canonical GitLab hosting and SSO before automation")
        return {"parameter": parameter, "value": selected, "basis": "selection_marker"}

    def verify_original_enrollment(self):
        """Pre-marker maintenance requires complete original automation state."""
        if self.hosting_selection["basis"] != "original_enrollment":
            return
        expected = configuration(self.variables)["runtime_config_map"]
        previous = gitlab.state_output(self.existing, "runtime_config_map")
        require(previous in (expected, {key: value for key, value in expected.items() if key != NATIVE_READERS_KEY}),
                "Missing GitLab selection marker requires the complete original enrolled runtime output")
        for address in ADDRESSES:
            kind, name = address.split(".", 1)
            name, _, index = name.partition("[")
            instances = [instance["attributes"] for resource in self.existing.get("resources", [])
                         if resource.get("mode", "managed") == "managed" and not resource.get("module")
                         and resource.get("type") == kind and resource.get("name") == name
                         for instance in resource.get("instances", [])
                         if not index or instance.get("index_key") == json.loads(index[:-1])]
            require(len(instances) == 1, "Missing GitLab selection marker requires all six original automation resources")

    def verify_hosting_selection(self):
        require(self.read_hosting_selection() == self.hosting_selection,
                "GitLab hosting selection changed during native credential refresh")

    def discover(self):
        self.account = self.args.account
        self.principal = self.identity()
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=ROOT, label="source").strip()
        self.source_dirty = bool(self.command(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT, label="source-status").strip())
        self.source_files = {str(path.relative_to(ROOT)): digest(path) for path in (
            Path(__file__), HERE / "deploy-gitlab.py", MODULE / "automation/infra/main.tf")}
        self.receipt.update(account_id=self.account, principal_arn=self.principal, source_sha=self.source,
                            source_dirty=self.source_dirty, source_files_sha256=self.source_files, activation_performed=False)
        self.states = {}
        platform = self.read_state(f"{self.args.env}/platform/terraform.tfstate", "platform")
        self.states["platform"] = platform
        for name in ("gateway", "webhook-ingress", "gitlab"):
            self.states[name] = self.read_state(f"{self.args.env}/modules/{name}/terraform.tfstate", name)
        self.existing = self.read_state(f"{self.args.env}/modules/gitlab-automation/terraform.tfstate", "gitlab-automation", optional=True)
        self.verify_registry_ownership()
        gateway, webhook, hosting = (self.states[k] for k in ("gateway", "webhook-ingress", "gitlab"))
        self.legacy_webhook_secret_enabled = legacy_webhook_selected(webhook)
        self.hosting_selection = self.read_hosting_selection()
        domain = gitlab.state_output(gateway, "frontend_cloudfront_domain_name")
        require(isinstance(domain, str) and re.fullmatch(r"[a-z0-9]+\.cloudfront\.net", domain), "Original gateway domain is unavailable")
        self.instance = "https://" + domain + "/gitlab"
        endpoint = gitlab.state_output(webhook, "api_endpoint")
        api = owned(webhook, "aws_api_gateway_rest_api", "webhook")
        require(endpoint == f"https://{api['id']}.execute-api.{self.args.region}.amazonaws.com/{self.args.env}",
                "Webhook URL differs from its original owned API")
        role_arns = {
            "gateway_role_name": owned(platform, "aws_iam_role", "gateway_service_irsa", "module.eks")["arn"],
            "flow_engine_role_name": owned(gateway, "aws_lambda_function", "tick", "module.orchestration_tick[0]")["role"],
            "webhook_role_name": owned(webhook, "aws_lambda_function", "github_webhook")["role"],
            "home_reconciler_role_name": gitlab.state_output(hosting, "home_reconciler_role_arn"),
        }
        self.variables = {"account_id": self.account, "environment": self.args.env, "aws_region": self.args.region,
                          "gitlab_instance": self.instance, "webhook_url": endpoint + "/gitlab", "role_arns": role_arns}
        self.role_ids = {}
        for key, arn in role_arns.items():
            name = role_name(arn, self.account)
            role = self.client("iam").get_role(RoleName=name)["Role"]
            require(role["Arn"] == arn, "Existing role identity changed")
            self.role_ids[name] = role["RoleId"]
            self.variables[key] = name
        require(len(set(role_arns.values())) == 4, "Automation requires four distinct existing service roles")
        require(owned(hosting, "aws_iam_role", "home_reconciler")["arn"] == role_arns["home_reconciler_role_name"],
                "GitLab reconciler output differs from its original owned role")
        require(owned(webhook, "aws_iam_role", "lambda_execution")["arn"] == role_arns["webhook_role_name"]
                and owned(gateway, "aws_iam_role", "tick", "module.orchestration_tick[0]")["arn"] == role_arns["flow_engine_role_name"],
                "Existing functions differ from their original owned service roles")
        self.verify_original_enrollment()
        self.receipt["hosting_selection"] = self.hosting_selection
        values = {k: v for k, v in self.variables.items() if k != "role_arns"}
        private_json(self.work / "gitlab-automation.tfvars.json", values)
        self.backend = {"bucket": self.bucket, "key": f"{self.args.env}/modules/gitlab-automation/terraform.tfstate",
                        "region": self.args.region, "encrypt": True, "dynamodb_table": "adp-terraform-locks"}
        private_json(self.work / "backend.json", self.backend)
        self.record("preflight", {"status": "passed", "new_module": not bool(self.existing)})

    def verify_registry_ownership(self, *, ready=False):
        """A same-named registry or resource policy outside state is never adopted."""
        from botocore.exceptions import ClientError
        name = f"adp-{self.args.env}-gitlab-automation"
        arn = f"arn:aws:dynamodb:{self.args.region}:{self.account}:table/{name}"
        tables = [i["attributes"] for r in self.existing.get("resources", [])
                  if r.get("mode", "managed") == "managed" and r.get("type") == "aws_dynamodb_table"
                  and r.get("name") == "repositories" for i in r.get("instances", [])]
        policies = [i["attributes"] for r in self.existing.get("resources", [])
                    if r.get("mode", "managed") == "managed" and r.get("type") == "aws_dynamodb_resource_policy"
                    and r.get("name") == "repositories" for i in r.get("instances", [])]
        require(len(tables) <= 1 and len(policies) <= 1, "Ambiguous automation registry ownership")
        try:
            table = self.client("dynamodb").describe_table(TableName=name)["Table"]
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            require(not ready and not tables and not policies, "Tracked automation registry is missing; reconcile its original state")
            return
        require(tables and table.get("TableArn") == arn and tables[0].get("arn") == arn,
                "Automation registry exists outside its original state; no resources applied")
        if ready:
            require(table.get("TableStatus") == "ACTIVE" and table.get("DeletionProtectionEnabled") is True,
                    "Automation registry is not active with deletion protection")
            backups = self.client("dynamodb").describe_continuous_backups(TableName=name)["ContinuousBackupsDescription"]
            require(backups.get("PointInTimeRecoveryDescription", {}).get("PointInTimeRecoveryStatus") == "ENABLED",
                    "Automation registry recovery protection is not enabled")
        try:
            policy = self.client("dynamodb").get_resource_policy(ResourceArn=arn)
        except ClientError as error:
            if error.response["Error"]["Code"] != "PolicyNotFoundException":
                raise
            require(not ready and not policies, "Tracked automation resource policy is missing")
            return
        require(policies and policies[0].get("resource_arn") == arn,
                "Automation resource policy exists outside its original state")
        require(json.loads(policy["Policy"]) == json.loads(policies[0]["policy"]),
                "Automation resource policy changed outside its original state")

    def verify_retained_states(self):
        checks = []
        for name in ("platform", "gateway", "webhook-ingress", "gitlab"):
            previous = self.receipt[name + "_state"]
            body = self.client("s3").get_object(Bucket=self.bucket, Key=previous["key"], ExpectedBucketOwner=self.account)["Body"].read()
            after = json.loads(body)
            unchanged = (after.get("lineage") == previous["lineage"] and after.get("serial") == previous["serial"]
                         and hashlib.sha256(body).hexdigest() == previous["sha256"])
            checks.append({"module": name, "lineage_retained": after.get("lineage") == previous["lineage"],
                           "state_unchanged": unchanged})
        private_json(self.work / "retained-state-verification.json", {"checks": checks})
        require(all(check["state_unchanged"] for check in checks), "A prerequisite owner state changed during automation preparation; reconcile before continuing")

    def plan_module(self):
        root = MODULE / "automation/infra"
        backend = self.work / "backend.tfvars"
        backend.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in self.backend.items()) + "\n")
        backend.chmod(0o600)
        self.terraform(root, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "automation-init")
        plan = self.work / "gitlab-automation.tfplan"
        self.terraform(root, ["plan", "-input=false", f"-var-file={self.work / 'gitlab-automation.tfvars.json'}", f"-out={plan}"], "automation-plan")
        plan.chmod(0o600)
        document = json.loads(self.terraform(root, ["show", "-json", plan], "automation-plan-json"))
        private_json(self.work / "gitlab-automation.plan.json", document)
        self.contract = plan_contract(document, self.variables)
        # Plan consumers can preview the downstream canonical wiring without
        # applying this module or editing customer configuration files.
        private_json(self.work / "configuration.planned.json", configuration(
            self.variables, legacy_webhook_secret_enabled=getattr(self, "legacy_webhook_secret_enabled", False)))
        private_json(self.work / "iam-prerequisites.json", {
            "account_id": self.account, "region": self.args.region, "environment": self.args.env,
            "principal_arn": self.principal, "source_sha": self.source, "backend": self.backend,
            "source_dirty": self.source_dirty, "source_files_sha256": self.source_files,
            "plan": str(plan), "plan_sha256": digest(plan), **self.contract,
            "note": "After scoped prerequisites are provisioned, import exact matching policies and create a fresh plan. Never replay this create plan or adopt temporary operator permissions.",
        })
        self.record("infrastructure-plan", {"status": "passed", "plan_sha256": digest(plan),
                                             "resource_changes": len(gitlab.changed_resources(document))})
        return plan

    def import_prerequisites(self, manifest=None):
        """Explicit adoption only after exact API policy comparison, then re-plan."""
        candidates = selected_imports(self.contract, manifest, account=self.account, region=self.args.region,
                                      environment=self.args.env, backend=self.backend, principal=self.principal)
        require(self.identity() == self.principal, "Operator identity changed before automation import")
        for name, identifier in self.role_ids.items():
            require(self.client("iam").get_role(RoleName=name)["Role"]["RoleId"] == identifier,
                    "An existing service role was replaced after planning")
        # Verify every selected candidate before changing Terraform state. Other
        # missing policies may be created by the reviewed operator apply later.
        for row in candidates.values():
            actual = self.client("iam").get_role_policy(RoleName=row["role_name"], PolicyName=row["policy_name"])
            require(actual.get("PolicyDocument") == row["policy"], f"Scoped prerequisite differs from its canonical policy: {row['address']}")
        for name in ("gitlab-automation.tfplan", "gitlab-automation.plan.json", "iam-prerequisites.json"):
            target = self.work / ("before-import-" + name)
            require(not target.exists(), "Import evidence already exists; reconcile the previous attempt before retrying")
            shutil.copyfile(self.work / name, target)
            target.chmod(0o600)
        for item in self.contract["imports"]:
            if item["address"] not in candidates:
                continue
            self.terraform(MODULE / "automation/infra", ["import", "-input=false",
                           f"-var-file={self.work / 'gitlab-automation.tfvars.json'}", item["address"], item["id"]], "automation-import")
        self.record("iam-imports", {"status": "passed", "addresses": sorted(candidates)})
        return set(candidates)

    def apply_module(self, plan):
        require(self.identity() == self.principal, "Operator identity changed before automation apply")
        require(digest(plan) == self.receipt["stages"]["infrastructure-plan"]["plan_sha256"], "Saved automation plan changed")
        if self.args.require_no_iam_changes:
            require(not self.contract["checks"], "Fresh automation plan still changes IAM; no infrastructure applied")
        self.verify_registry_ownership()
        from botocore.exceptions import ClientError
        for name, identifier in self.role_ids.items():
            require(self.client("iam").get_role(RoleName=name)["Role"]["RoleId"] == identifier,
                    "An existing service role was replaced after planning")
        # Terraform PutRolePolicy overwrites existing inline documents. A create
        # plan may not silently adopt a policy created outside this backend.
        for row in self.contract["policies"]:
            if row["actions"] != ["create"]:
                continue
            try:
                self.client("iam").get_role_policy(RoleName=row["role_name"], PolicyName=row["policy_name"])
            except ClientError as error:
                if error.response["Error"]["Code"] != "NoSuchEntity":
                    raise
            else:
                raise gitlab.InstallError("An automation policy exists outside state; verify and import its exact document before applying")
        checks = []
        for check in self.contract["checks"]:
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            response = self.client("iam").simulate_principal_policy(
                PolicySourceArn=self.principal, ActionNames=[check["action"]], ResourceArns=[check["resource"]],
                ContextEntries=[{"ContextKeyName": "aws:CurrentTime", "ContextKeyValues": [now], "ContextKeyType": "date"}])
            results = response["EvaluationResults"]
            checks.append({**check, "simulated_at": now, "allowed": bool(results) and all(r["EvalDecision"] == "allowed" for r in results),
                           "evaluations": results})
        private_json(self.work / "iam-access-check.json", {"principal_arn": self.principal, "checks": checks})
        require(all(c["allowed"] for c in checks), "Scoped automation IAM prerequisites are not ready; no infrastructure applied")
        self.terraform(MODULE / "automation/infra", ["apply", "-input=false", "-auto-approve", plan], "automation-apply")
        outputs = json.loads(self.terraform(MODULE / "automation/infra", ["output", "-json"], "automation-outputs"))
        expected = configuration(self.variables, legacy_webhook_secret_enabled=getattr(self, "legacy_webhook_secret_enabled", False))
        actual = {key: value["value"] for key, value in outputs.items()}
        # Ingress selection is a launcher dependency, outside the registry module.
        expected_outputs = json.loads(json.dumps(expected))
        expected_outputs["webhook_configuration"].pop("gitlab_webhook_enabled")
        expected_outputs["webhook_configuration"].pop("gitlab_legacy_webhook_secret_enabled")
        require(actual == expected_outputs, "Automation outputs differ from the reviewed role/instance bindings")
        for row in self.contract["policies"]:
            value = self.client("iam").get_role_policy(RoleName=row["role_name"], PolicyName=row["policy_name"])
            require(value.get("PolicyDocument") == row["policy"], "Applied automation policy differs from its saved plan")
        after = json.loads(self.terraform(MODULE / "automation/infra", ["state", "pull"], "automation-state-after"))
        private_json(self.work / "gitlab-automation-state-after.json", after)
        require(after.get("lineage") and (not self.existing or after["lineage"] == self.existing["lineage"]),
                "Original automation state lineage changed")
        self.existing = after
        self.verify_registry_ownership(ready=True)
        self.verify_retained_states()
        self.receipt["state_after"] = {"lineage": after["lineage"], "serial": after["serial"]}
        for filename, key in (("gateway.tfvars.json", "gateway_configuration"),
                              ("webhook-ingress.tfvars.json", "webhook_configuration"),
                              ("runtime-configmap-data.json", "runtime_config_map")):
            private_json(self.work / filename, expected[key])
        private_json(self.work / "configuration.json", expected)
        self.record("infrastructure-apply", {"status": "passed", "configuration": str(self.work / "configuration.json")})

    def plan_credential_preparation(self):
        """Read-only native preview, bound to original state and current source."""
        require(not self.source_dirty, "Credential preparation requires committed source")
        require(not self.contract["checks"], "Prepare/import the exact IAM prerequisites before credential preparation")
        platform = self.states["platform"]
        cluster, vpc = (gitlab.state_output(platform, key) for key in ("eks_cluster_name", "vpc_id"))
        require(cluster and vpc, "Original platform state lacks EKS/VPC identity")
        live = self.client("eks").describe_cluster(name=cluster)["cluster"]
        require(live["arn"] == f"arn:aws:eks:{self.args.region}:{self.account}:cluster/{cluster}"
                and live["resourcesVpcConfig"]["vpcId"] == vpc, "Credential preparation EKS target changed")
        self.command(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", self.args.region,
                      "--kubeconfig", self.work / "kubeconfig"], label="preparation-kubeconfig")
        gateway = json.loads(self.kubectl(["get", "deployment", "bedrockgateway", "-o", "json"], label="preparation-gateway"))
        require(gateway.get("status", {}).get("readyReplicas", 0) == gateway["spec"]["replicas"] > 0,
                "Credential preparation requires a healthy gateway")
        image = gateway["spec"]["template"]["spec"]["containers"][0]["image"]
        require(re.fullmatch(rf"{self.account}\.dkr\.ecr\.{self.args.region}\.amazonaws\.com/[^\s]+@sha256:[a-f0-9]{{64}}", image),
                "Credential preparation requires the target's immutable gateway image")
        # Verify the installed implementation, not an operator assertion about an
        # image tag. Imports here read code only; the SQL query reads migration205.
        hashes = {name: digest(ROOT / f"modules/gateway/src/gitlab/{name}.py") for name in PREPARATION_SOURCE}
        check = """import asyncio,hashlib,importlib,json,pathlib
from sqlalchemy import text
from src.shared.database import get_session_factory
expected = json.loads(__import__('sys').argv[1])
for name,value in expected.items():
 module=importlib.import_module('src.gitlab.'+name)
 assert hashlib.sha256(pathlib.Path(module.__file__).read_bytes()).hexdigest()==value, 'Deploy matching gateway source first'
async def main():
 async with get_session_factory()() as db:
  assert await db.scalar(text("SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='product_gitlab_automation' AND column_name='credential_preparation_project_id'")) == 1, 'Deploy migration205 first'
asyncio.run(main())
"""
        self.kubectl(["exec", "deployment/bedrockgateway", "--", "python", "-c", check, json.dumps(hashes)], label="preparation-source-schema")
        deployment = json.loads(self.kubectl(["get", "deployment", "gitlab-home-reconciler", "-o", "json"], label="preparation-home"))
        metadata, spec = deployment["metadata"], deployment["spec"]["template"]["spec"]
        require(metadata.get("uid") and metadata.get("resourceVersion") and spec.get("serviceAccountName") == "gitlab-home-reconciler"
                and len(spec.get("containers", [])) == 1, "Credential preparation reconciler ownership is unavailable")
        container = spec["containers"][0]
        require(container.get("name") == "reconciler" and container.get("command") == ["python", "-m", "src.gitlab.home_worker"],
                "Credential preparation found a different reconciler")
        account = json.loads(self.kubectl(["get", "serviceaccount", "gitlab-home-reconciler", "-o", "json"], label="preparation-service-account"))
        require(account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn")
                == self.variables["role_arns"]["home_reconciler_role_name"], "Reconciler role differs from the original GitLab state")
        # This stage cannot reconfigure an already enrolled platform or shadow an
        # activation variable supplied through any current ConfigMap/explicit env.
        manifest = preparation_manifest(self.variables, self.existing.get("lineage"))
        absent = """import json,os,sys
assert not any(os.getenv(k) for k in ('ADP_GITLAB_AUTOMATION_TABLE','ADP_GITLAB_AUTOMATION_WEBHOOK_URL','ADP_GITLAB_AUTOMATION_PRODUCER_ROLE')), 'Ordinary automation already configured'
expected=json.loads(sys.argv[1])
current={k:os.getenv(k) for k in expected}
assert not any(v is not None for v in current.values()) or current==expected, 'Credential access is partial or differs from original roles'
"""
        self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", absent, json.dumps(manifest["data"])], label="preparation-inert-runtime")
        raw = self.kubectl(["get", "configmap", PREPARATION_CONFIG, "--ignore-not-found", "-o", "json"], label="preparation-config-before").strip()
        previous = json.loads(raw) if raw else None
        if previous is not None:
            require(previous.get("data") == manifest["data"]
                    and all(previous["metadata"].get(key, {}).get(k) == v
                            for key in ("labels", "annotations") for k, v in manifest["metadata"][key].items()),
                    "Credential preparation ConfigMap is not owned by the original state/roles")
        refs = container.get("envFrom", [])
        selected = [row for row in refs if row.get("configMapRef", {}).get("name") == PREPARATION_CONFIG]
        require(len(selected) <= 1 and (not selected or selected == [{"configMapRef": {"name": PREPARATION_CONFIG, "optional": True}}]),
                "Credential preparation ConfigMap reference changed")
        require(not selected or refs[-1] == selected[0], "Credential preparation ConfigMap must be the final envFrom reference")
        require(not any(row.get("name") in PREPARATION_KEYS for row in container.get("env", [])),
                "Explicit credential access would shadow canonical configuration")
        patch = [{"op": "test", "path": "/metadata/uid", "value": metadata["uid"]},
                 {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]}]
        if not selected:
            patch.append({"op": "add", "path": "/spec/template/spec/containers/0/envFrom",
                          "value": [*refs, {"configMapRef": {"name": PREPARATION_CONFIG, "optional": True}}]})
        if container["image"] != image:
            patch.append({"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": image})
        annotations = deployment["spec"]["template"]["metadata"].get("annotations", {})
        fingerprint = hashlib.sha256(json.dumps(manifest["data"], sort_keys=True).encode()).hexdigest()
        if annotations.get("adp.io/credential-preparation") != fingerprint:
            patch.append({"op": "add", "path": "/spec/template/metadata/annotations",
                          "value": {**annotations, "adp.io/credential-preparation": fingerprint}})
        self.preparation = {"manifest": manifest, "previous_uid": previous["metadata"]["uid"] if previous else None,
                            "deployment_uid": metadata["uid"], "patch": patch, "image": image, "source_files_sha256": hashes}
        private_json(self.work / "credential-preparation-preview.json", self.preparation)
        self.record("credential-preparation-plan", {"status": "planned", "preview": str(self.work / "credential-preparation-preview.json"),
                                                   "ordinary_automation_activation": False, "iam_changes": False})

    def apply_credential_preparation(self):
        require(self.identity() == self.principal, "Operator identity changed before credential preparation")
        self.verify_retained_states()
        selected = self.preparation
        home = json.loads(self.kubectl(["get", "deployment", "gitlab-home-reconciler", "-o", "json"], label="preparation-home-recheck"))
        require(home["metadata"]["uid"] == selected["deployment_uid"]
                and home["metadata"]["resourceVersion"] == selected["patch"][1]["value"], "Reconciler changed after credential preparation preview")
        account = json.loads(self.kubectl(["get", "serviceaccount", "gitlab-home-reconciler", "-o", "json"], label="preparation-service-account"))
        require(account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn")
                == self.variables["role_arns"]["home_reconciler_role_name"], "Reconciler role changed after credential preparation preview")
        raw = self.kubectl(["get", "configmap", PREPARATION_CONFIG, "--ignore-not-found", "-o", "json"], label="preparation-config-recheck").strip()
        current = json.loads(raw) if raw else None
        require((current["metadata"]["uid"] if current else None) == selected["previous_uid"], "Credential preparation ConfigMap changed after preview")
        if current is None:
            # Create, never apply/adopt a same-name ConfigMap after an uncertain response.
            self.kubectl(["create", "-f", "-"], input_text=json.dumps(selected["manifest"]), label="preparation-config-create")
        else:
            require(current.get("data") == selected["manifest"]["data"]
                    and all(current["metadata"].get(key, {}).get(k) == v for key in ("labels", "annotations")
                            for k, v in selected["manifest"]["metadata"][key].items()), "Credential preparation configuration changed after preview")
        if len(selected["patch"]) > 2:
            self.kubectl(["patch", "deployment", "gitlab-home-reconciler", "--type=json", "-p", json.dumps(selected["patch"])], label="preparation-home-patch")
        self.kubectl(["rollout", "status", "deployment/gitlab-home-reconciler", "--timeout=300s"], label="preparation-rollout")
        verify = """import json,os,sys
from src.gitlab.automation_credentials import credential_access
expected=json.loads(sys.argv[1])
assert credential_access() is not None
assert all(os.environ.get(k)==v for k,v in expected.items())
assert not any(os.getenv(k) for k in ('ADP_GITLAB_AUTOMATION_TABLE','ADP_GITLAB_AUTOMATION_WEBHOOK_URL','ADP_GITLAB_AUTOMATION_PRODUCER_ROLE'))
"""
        self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", verify, json.dumps(selected["manifest"]["data"])], label="preparation-runtime-readback")
        actual = json.loads(self.kubectl(["get", "deployment", "gitlab-home-reconciler", "-o", "json"], label="preparation-home-after"))
        require(actual["metadata"]["uid"] == selected["deployment_uid"]
                and actual["spec"]["template"]["spec"]["containers"][0]["image"] == selected["image"], "Reconciler identity changed during credential preparation")
        config = json.loads(self.kubectl(["get", "configmap", PREPARATION_CONFIG, "-o", "json"], label="preparation-config-after"))
        require(config.get("data") == selected["manifest"]["data"], "Credential preparation ConfigMap changed during rollout")
        check = """import asyncio,json
from sqlalchemy import text
from src.shared.database import get_session_factory
async def main():
 async with get_session_factory()() as db:
  pending=await db.scalar(text("SELECT count(*) FROM product_gitlab_automation a JOIN products p ON p.tenant_id=a.tenant_id AND p.id=a.product_id WHERE a.credential_preparation_project_id IS NOT NULL AND p.archived_at IS NULL AND p.lifecycle_status != 'retired' AND (a.enabled OR a.status != 'credentials_ready' OR a.checked_at IS NULL OR a.checked_at < now() - interval '3 minutes')"))
  print(json.dumps({'pending_or_failed':pending}))
asyncio.run(main())
"""
        def prepared():
            self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-m", "src.gitlab.home_worker", "--once"], label="preparation-worker-pass")
            result = self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", check], label="preparation-status-readback")
            return json.loads(result.strip().splitlines()[-1])["pending_or_failed"] == 0
        self.wait_for("owner-selected credential preparation", prepared, timeout=300)
        self.verify_retained_states()
        self.receipt["credential_preparation_configured"] = True
        self.record("credential-preparation-apply", {"status": "passed", "deployment_uid": selected["deployment_uid"],
                                                    "configmap_uid": config["metadata"]["uid"], "image": selected["image"],
                                                    "ordinary_automation_activation": False})

    def runtime_worker(self):
        record = json.loads((Path(self.args.worker_installation_directory) / "worker-installation.json").read_text())
        job = json.loads(self.kubectl(["get", "scaledjob", "agent-scaledjob", "-n", "adp-agents", "-o", "json"], label="activation-worker"))
        phase = verify_worker(record, job, account=self.account, region=self.args.region, environment=self.args.env,
                              source=self.source, lineage=self.states["webhook-ingress"]["lineage"])
        return record, phase

    def native_refresh_state(self):
        """A runtime-only refresh must not adopt, import or write any backend."""
        self.verify_hosting_selection()
        self.verify_original_enrollment()
        self.verify_retained_states()
        previous = self.receipt["gitlab-automation_state"]
        body = self.client("s3").get_object(Bucket=self.bucket, Key=previous["key"], ExpectedBucketOwner=self.account)["Body"].read()
        require(hashlib.sha256(body).hexdigest() == previous["sha256"], "Original automation state changed during native credential refresh")
        for name, identifier in self.role_ids.items():
            require(self.client("iam").get_role(RoleName=name)["Role"]["RoleId"] == identifier,
                    "An original automation service role was replaced")
        for row in self.contract["policies"]:
            actual = self.client("iam").get_role_policy(RoleName=row["role_name"], PolicyName=row["policy_name"])
            require(actual.get("PolicyDocument") == row["policy"], "Original automation policy changed during native credential refresh")

    def native_refresh_readback(self, expected, *, installed=False):
        """Read runtime/source/ownership without executing a reconciliation pass."""
        deployments, accounts, inputs = {}, {}, {}
        hashes = {name: digest(ROOT / f"modules/gateway/src/gitlab/{name}.py")
                  for name in (*PREPARATION_SOURCE, "automation_routes", "automation_registry")}
        check_source = """import hashlib,importlib,json,pathlib,sys
for name,value in json.loads(sys.argv[1]).items():
 module=importlib.import_module('src.gitlab.'+name)
 assert hashlib.sha256(pathlib.Path(module.__file__).read_bytes()).hexdigest()==value, 'Deploy matching native credential source first'
"""
        for name, role in (("bedrockgateway", "gateway_role_name"), ("gitlab-home-reconciler", "home_reconciler_role_name")):
            value = json.loads(self.kubectl(["get", "deployment", name, "-o", "json"], label="native-refresh-deployment"))
            meta, spec, status = value.get("metadata", {}), value.get("spec", {}), value.get("status", {})
            require(meta.get("uid") and meta.get("resourceVersion") and spec.get("replicas", 0) > 0
                    and all(status.get(k) == spec["replicas"] for k in ("readyReplicas", "updatedReplicas", "availableReplicas"))
                    and status.get("observedGeneration", 0) >= meta.get("generation", 1),
                    f"Native credential refresh requires a healthy completed {name} rollout")
            pod = spec["template"]["spec"]
            containers = pod.get("containers", [])
            require(containers and re.fullmatch(rf"{self.account}\.dkr\.ecr\.{self.args.region}\.amazonaws\.com/[^\s]+@sha256:[a-f0-9]{{64}}",
                                               containers[0].get("image", "")), "Native credential refresh requires an immutable target-account image")
            account_name = pod.get("serviceAccountName")
            require(isinstance(account_name, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", account_name), "Runtime service account is missing")
            account = json.loads(self.kubectl(["get", "serviceaccount", account_name, "-o", "json"], label="native-refresh-service-account"))
            require(account.get("metadata", {}).get("uid") and account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn")
                    == self.variables["role_arns"][role], "Runtime service account differs from its original role")
            accounts[name] = {k: account["metadata"].get(k) for k in ("uid", "annotations")}
            if name == "gitlab-home-reconciler":
                require(account_name == "gitlab-home-reconciler" and len(containers) == 1
                        and containers[0].get("name") == "reconciler"
                        and containers[0].get("command") == ["python", "-m", "src.gitlab.home_worker"],
                        "Native credential refresh found a different reconciler")
                container = containers[0]
                require(not any(row.get("name") == NATIVE_READERS_KEY for row in container.get("env", [])),
                        "Explicit native credential readers shadow the canonical ConfigMap")
                require(all(row.get("name") not in expected or row.get("value") == expected[row["name"]]
                            for row in container.get("env", [])), "Explicit automation environment differs from original configuration")
                refs = container.get("envFrom", [])
                require(0 < len(refs) <= 20 and all(set(row) <= {"configMapRef", "prefix"} and row.get("configMapRef", {}).get("name") for row in refs),
                        "Native credential refresh requires inspectable ConfigMap environment references")
                require(sum(row.get("configMapRef", {}).get("name") == "adp-gitlab-runtime" and not row.get("prefix") for row in refs) == 1,
                        "Reconciler must consume the original runtime ConfigMap exactly once")
                for reference in refs:
                    selected = reference["configMapRef"]
                    raw = self.kubectl(["get", "configmap", selected["name"], "--ignore-not-found", "-o", "json"], label="native-refresh-env-source").strip()
                    observed = json.loads(raw) if raw else None
                    require(observed is not None or selected.get("optional") is True, "Required reconciler environment ConfigMap is missing")
                    inputs[selected["name"]] = observed
                    values = {(reference.get("prefix") or "") + key: item for key, item in (observed or {}).get("data", {}).items()}
                    if selected["name"] != "adp-gitlab-runtime":
                        require(NATIVE_READERS_KEY not in values, "Another environment source shadows native credential readers")
                        require(all(key not in values or values[key] == item for key, item in expected.items()),
                                "Another environment source changes existing automation configuration")
            # The ordinary Gateway rollout intentionally excludes this worker.
            # Before maintenance, its owned healthy deployment may still use the
            # previous release. The target always comes from the verified live
            # Gateway; both runtimes must match it after the fenced rollout.
            if name == "bedrockgateway" or installed or containers[0]["image"] == deployments["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"]:
                self.kubectl(["exec", "deployment/" + name, "--", "python", "-c", check_source, json.dumps(hashes)], label="native-refresh-source")
            deployments[name] = {"uid": meta["uid"], "spec": {k: v for k, v in spec.items() if name != "bedrockgateway" or k != "replicas"}}
        require(not installed or deployments["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"]
                == deployments["gitlab-home-reconciler"]["spec"]["template"]["spec"]["containers"][0]["image"],
                "Gateway and reconciler must run the same verified source image")
        runtime = inputs["adp-gitlab-runtime"]
        require(runtime and runtime.get("metadata", {}).get("uid") and runtime["metadata"].get("resourceVersion"), "Original runtime ConfigMap identity missing")
        runtime_data(runtime, expected)
        require(all(runtime["data"].get(key) == value for key, value in expected.items() if key != NATIVE_READERS_KEY),
                "Complete ordinary GitLab automation enrollment before native credential refresh")
        require(NATIVE_READERS_KEY not in runtime["data"] or runtime["data"][NATIVE_READERS_KEY] == expected[NATIVE_READERS_KEY],
                "Existing native credential readers differ from original roles")
        actual_expected = {key: value for key, value in expected.items() if key != NATIVE_READERS_KEY}
        permitted_native = [expected[NATIVE_READERS_KEY]] if installed else (
            [None, expected[NATIVE_READERS_KEY]] if NATIVE_READERS_KEY in runtime["data"] else [None])
        check_env = """import json,os,sys
expected=json.loads(sys.argv[1]); permitted_native=json.loads(sys.argv[2])
assert all(os.environ.get(key)==value for key,value in expected.items()), 'Existing automation environment changed'
assert os.getenv('ADP_GITLAB_NATIVE_CREDENTIAL_READERS') in permitted_native, 'Untracked native credential reader environment'
"""
        self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", check_env, json.dumps(actual_expected),
                      json.dumps(permitted_native)], label="native-refresh-environment")
        worker = json.loads(self.kubectl(["get", "scaledjob", "agent-scaledjob", "-n", "adp-agents", "-o", "json"], label="native-refresh-worker"))
        require(worker.get("metadata", {}).get("uid") and worker.get("spec"), "Original protected worker state is unavailable")
        return {"deployments": deployments, "service_accounts": accounts, "environment_sources": inputs,
                "worker": {"uid": worker["metadata"]["uid"], "annotations": worker["metadata"].get("annotations", {}), "spec": worker["spec"]},
                "product_intents": self.runtime_intents(), "source_files_sha256": hashes}

    def plan_native_credentials_refresh(self):
        require(not self.source_dirty and self.existing.get("lineage"), "Native credential refresh requires committed source and original automation state")
        document = json.loads((self.work / "gitlab-automation.plan.json").read_text())
        plan_contract(document, self.variables)
        require(not gitlab.changed_resources(document), "Native credential refresh requires a fresh full plan with no managed-resource changes")
        expected = configuration(self.variables)["runtime_config_map"]
        output_delta = []
        for name, change in document.get("output_changes", {}).items():
            if change["actions"] == ["no-op"]:
                continue
            require(name == "runtime_config_map" and change["actions"] == ["update"]
                    and change.get("before") == {key: value for key, value in expected.items() if key != NATIVE_READERS_KEY}
                    and change.get("after") == expected and not gitlab.contains_unknown(change.get("after_unknown")),
                    "Native credential refresh found an unrelated or unknown Terraform output change")
            output_delta.append(name)
        self.native_refresh_state()
        self.verify_registry_ownership(ready=True)
        platform = self.states["platform"]
        cluster = gitlab.state_output(platform, "eks_cluster_name")
        live = self.client("eks").describe_cluster(name=cluster)["cluster"]
        require(live["arn"] == f"arn:aws:eks:{self.args.region}:{self.account}:cluster/{cluster}"
                and live["resourcesVpcConfig"]["vpcId"] == gitlab.state_output(platform, "vpc_id"), "Native credential refresh EKS target changed")
        self.command(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", self.args.region,
                      "--kubeconfig", self.work / "kubeconfig"], label="native-refresh-kubeconfig")
        observed = self.native_refresh_readback(expected)
        image = observed["deployments"]["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"]
        self.native_refresh = {"before": observed, "expected": expected, "output_only_delta": output_delta, "image": image,
                               "marker": hashlib.sha256(json.dumps([self.existing["lineage"], expected[NATIVE_READERS_KEY], image]).encode()).hexdigest()}
        private_json(self.work / "native-credentials-refresh-preview.json", self.native_refresh)
        self.record("native-credentials-refresh-plan", {"status": "planned", "managed_resource_changes": 0,
                    "output_only_delta": output_delta, "terraform_apply": False, "iam_changes": False,
                    "target_image_from_verified_gateway": image,
                    "preview": str(self.work / "native-credentials-refresh-preview.json")})

    def apply_native_credentials_refresh(self):
        require(self.identity() == self.principal, "Operator identity changed before native credential refresh")
        self.native_refresh_state()
        selected = self.native_refresh
        before, expected = selected["before"], selected["expected"]
        require(self.native_refresh_readback(expected) == before, "Native credential runtime, ownership or intent changed after preview")
        current = before["environment_sources"]["adp-gitlab-runtime"]
        if NATIVE_READERS_KEY not in current["data"]:
            patch = [{"op": "test", "path": "/metadata/uid", "value": current["metadata"]["uid"]},
                     {"op": "test", "path": "/metadata/resourceVersion", "value": current["metadata"]["resourceVersion"]},
                     {"op": "add", "path": "/data/" + NATIVE_READERS_KEY, "value": expected[NATIVE_READERS_KEY]}]
            self.verify_hosting_selection()
            self.record("native-credentials-refresh-config", {"status": "applying", "write_attempted": True})
            self.kubectl(["patch", "configmap", "adp-gitlab-runtime", "--type=json", "-p", json.dumps(patch)], label="native-refresh-config-patch")
        name = "gitlab-home-reconciler"
        gateway = json.loads(self.kubectl(["get", "deployment", "bedrockgateway", "-o", "json"], label="native-refresh-gateway-recheck"))
        require(gateway["metadata"]["uid"] == before["deployments"]["bedrockgateway"]["uid"]
                and {key: value for key, value in gateway["spec"].items() if key != "replicas"} == before["deployments"]["bedrockgateway"]["spec"],
                "Verified Gateway changed before reconciler source rollout")
        home = json.loads(self.kubectl(["get", "deployment", name, "-o", "json"], label="native-refresh-rollout-owner"))
        require(home["metadata"]["uid"] == before["deployments"][name]["uid"] and home["spec"] == before["deployments"][name]["spec"],
                "Reconciler changed before native credential rollout")
        annotations = home["spec"]["template"]["metadata"].get("annotations", {})
        patch = [{"op": "test", "path": "/metadata/uid", "value": home["metadata"]["uid"]},
                 {"op": "test", "path": "/metadata/resourceVersion", "value": home["metadata"]["resourceVersion"]}]
        if home["spec"]["template"]["spec"]["containers"][0]["image"] != selected["image"]:
            patch.append({"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": selected["image"]})
        if annotations.get(NATIVE_READERS_MARKER) != selected["marker"]:
            patch.append({"op": "add", "path": "/spec/template/metadata/annotations", "value": {**annotations, NATIVE_READERS_MARKER: selected["marker"]}})
        if len(patch) > 2:
            self.verify_hosting_selection()
            self.record("native-credentials-refresh-rollout", {"status": "applying", "write_attempted": True})
            self.kubectl(["patch", "deployment", name, "--type=json", "-p", json.dumps(patch)], label="native-refresh-rollout-patch")
        self.kubectl(["rollout", "status", "deployment/" + name, "--timeout=300s"], label="native-refresh-rollout-ready")
        after = self.native_refresh_readback(expected, installed=True)
        # Compare all original values after removing only our exact owned delta.
        normalized, original = (json.loads(json.dumps(value)) for value in (after, before))
        native_config = normalized["environment_sources"]["adp-gitlab-runtime"]
        require(native_config["metadata"]["uid"] == current["metadata"]["uid"] and native_config["data"][NATIVE_READERS_KEY] == expected[NATIVE_READERS_KEY],
                "Native credential runtime changed during rollout")
        for value in (native_config, original["environment_sources"]["adp-gitlab-runtime"]):
            for key in ("resourceVersion", "managedFields"):
                value["metadata"].pop(key, None)
        if NATIVE_READERS_KEY not in current["data"]:
            native_config["data"].pop(NATIVE_READERS_KEY)
        normalized["deployments"][name]["spec"]["template"]["metadata"]["annotations"] = annotations
        normalized["deployments"][name]["spec"]["template"]["spec"]["containers"][0]["image"] = before["deployments"][name]["spec"]["template"]["spec"]["containers"][0]["image"]
        require(normalized == original, "Existing environment, Product intent or worker state changed during native credential refresh")
        self.native_refresh_state()
        self.receipt["native_credentials_refreshed"] = True
        self.record("native-credentials-refresh", {"status": "passed", "configmap_uid": current["metadata"]["uid"],
                    "deployment_uid": home["metadata"]["uid"], "image": selected["image"], "iam_changes": False, "terraform_apply": False,
                    "output_only_delta": selected["output_only_delta"], "existing_product_intents_preserved": True,
                    "worker_state_preserved": True, "gitlab_api_calls": 0, "agent_triggers": 0})

    def runtime_intents(self):
        # Only intent fields are compared. Reconciliation is expected to update
        # health/status and to add defaults for Products that had no settings.
        query = """import asyncio,json
from sqlalchemy import text
from src.shared.database import get_session_factory
async def main():
 async with get_session_factory()() as db:
  rows=(await db.execute(text('SELECT tenant_id, product_id, enabled, personas, revision, default_project_id, credential_preparation_project_id FROM product_gitlab_automation'))).mappings().all()
  print(json.dumps({str(r['tenant_id'])+':'+str(r['product_id']):dict(r) for r in rows},default=str))
asyncio.run(main())
"""
        return json.loads(self.kubectl(["exec", "deployment/bedrockgateway", "--", "python", "-c", query], label="activation-product-intents").strip().splitlines()[-1])

    def plan_runtime_activation(self):
        document = json.loads((self.work / "gitlab-automation.plan.json").read_text())
        require(all(row["change"]["actions"] == ["no-op"] for row in document["resource_changes"] if row.get("mode", "managed") == "managed"),
                "Complete the fresh automation infrastructure plan before runtime activation")
        self.verify_registry_ownership(ready=True)
        expected = configuration(self.variables, legacy_webhook_secret_enabled=self.legacy_webhook_secret_enabled)
        gateway, webhook = self.states["gateway"], self.states["webhook-ingress"]
        for name, state in (("gateway", gateway), ("webhook", webhook)):
            saved = gitlab.state_output(state, "release_configuration")
            require(isinstance(saved, dict) and all(saved.get(key) == value for key, value in expected[name + "_configuration"].items()),
                    f"Canonical {name} plan has not applied GitLab agent configuration")
        require(gitlab.state_output(gateway, "release_configuration").get("orchestration_agent_authority_enabled") is True,
                "Gateway protected authority is not ready")
        require(all(gitlab.state_output(webhook, "release_configuration").get(key) is True
                    for key in ("agent_authority_enabled", "agent_authority_runtime_ready")),
                "Canonical worker readiness is incomplete")
        function = owned(webhook, "aws_lambda_function", "gitlab_webhook")
        live = self.client("lambda").get_function_configuration(FunctionName=function["arn"])
        values = live.get("Environment", {}).get("Variables", {})
        require(live.get("Role") == self.variables["role_arns"]["webhook_role_name"] and live.get("State") == "Active"
                and values.get("ADP_GITLAB_AUTOMATION_TABLE") == expected["runtime_config_map"]["ADP_GITLAB_AUTOMATION_TABLE"]
                and values.get("ADP_GITLAB_AUTOMATION_INSTANCE") == self.instance
                and gitlab.state_output(webhook, "gitlab_webhook_url") == self.variables["webhook_url"],
                "GitLab ingress is not ready with its original registry and role")
        cluster = gitlab.state_output(self.states["platform"], "eks_cluster_name")
        cluster_live = self.client("eks").describe_cluster(name=cluster)["cluster"]
        require(cluster_live["arn"] == f"arn:aws:eks:{self.args.region}:{self.account}:cluster/{cluster}"
                and cluster_live["resourcesVpcConfig"]["vpcId"] == gitlab.state_output(self.states["platform"], "vpc_id"),
                "GitLab activation EKS target changed")
        self.command(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", self.args.region,
                      "--kubeconfig", self.work / "kubeconfig"], label="activation-kubeconfig")
        record, phase = self.runtime_worker()
        deployments = {}
        for name in ("bedrockgateway", "gitlab-home-reconciler"):
            value = json.loads(self.kubectl(["get", "deployment", name, "-o", "json"], label="activation-" + name))
            require(value.get("metadata", {}).get("uid") and value.get("status", {}).get("readyReplicas", 0) > 0,
                    f"GitLab activation needs a healthy {name}")
            spec = value["spec"]["template"]["spec"]
            require(spec["containers"][0]["image"] == record["gateway_image"], "Gateway/reconciler image differs from completed installation")
            if name == "gitlab-home-reconciler":
                require(spec.get("serviceAccountName") == "gitlab-home-reconciler"
                        and spec["containers"][0].get("command") == ["python", "-m", "src.gitlab.home_worker"],
                        "GitLab reconciler ownership differs")
            deployments[name] = value
        service_account = json.loads(self.kubectl(["get", "serviceaccount", "gitlab-home-reconciler", "-o", "json"], label="activation-home-role"))
        require(service_account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn")
                == self.variables["role_arns"]["home_reconciler_role_name"], "GitLab reconciler role differs from original state")
        previous = json.loads(self.kubectl(["get", "configmap", "adp-gitlab-runtime", "-o", "json"], label="activation-runtime-before"))
        desired = runtime_data(previous, expected["runtime_config_map"])
        preparation = self.kubectl(["get", "configmap", PREPARATION_CONFIG, "--ignore-not-found", "-o", "json"], label="activation-preparation-retained").strip()
        if preparation:
            data = json.loads(preparation).get("data", {})
            require(all(key not in data or data[key] == value for key, value in expected["runtime_config_map"].items()),
                    "Retained credential preparation shadows the original automation bindings")
        hashes = {name: digest(ROOT / f"modules/gateway/src/gitlab/{name}.py")
                  for name in (*PREPARATION_SOURCE, "automation_routes", "automation_registry")}
        verify = """import hashlib,importlib,json,pathlib,sys
for name,value in json.loads(sys.argv[1]).items():
 module=importlib.import_module('src.gitlab.'+name)
 assert hashlib.sha256(pathlib.Path(module.__file__).read_bytes()).hexdigest()==value, 'Deploy matching GitLab automation source first'
"""
        self.kubectl(["exec", "deployment/bedrockgateway", "--", "python", "-c", verify, json.dumps(hashes)], label="activation-source")
        self.activation = {"runtime_before": previous, "runtime_data": desired, "deployments": deployments,
                           "product_intents": self.runtime_intents(), "worker_phase": phase,
                           "worker_record": record, "expected_environment": expected["runtime_config_map"]}
        private_json(self.work / "runtime-activation-preview.json", self.activation)
        self.record("runtime-activation-plan", {"status": "planned", "worker_phase": phase,
                                                "preview": str(self.work / "runtime-activation-preview.json"),
                                                "model_calls": 0, "agent_triggers": 0})

    def apply_runtime_activation(self):
        require(self.identity() == self.principal, "Operator identity changed before GitLab activation")
        self.verify_retained_states()
        record, phase = self.runtime_worker()
        require(record == self.activation["worker_record"] and phase == self.activation["worker_phase"], "Worker installation changed after activation preview")
        previous = self.activation["runtime_before"]
        current = json.loads(self.kubectl(["get", "configmap", "adp-gitlab-runtime", "-o", "json"], label="activation-runtime-recheck"))
        require(current["metadata"]["uid"] == previous["metadata"]["uid"] and current.get("data") == previous.get("data"),
                "GitLab runtime changed after activation preview")
        for name, before in self.activation["deployments"].items():
            actual = json.loads(self.kubectl(["get", "deployment", name, "-o", "json"], label="activation-owner-recheck"))
            # HPA owns gateway replicas and may scale during this read-only
            # preview. Preserve its current count while pinning rollout inputs.
            ignored = {"replicas"} if name == "bedrockgateway" else set()
            require(actual["metadata"]["uid"] == before["metadata"]["uid"]
                    and {k: v for k, v in actual["spec"].items() if k not in ignored}
                    == {k: v for k, v in before["spec"].items() if k not in ignored},
                    "Gateway/reconciler changed after activation preview")
        if current["data"] != self.activation["runtime_data"]:
            patch = [{"op": "test", "path": "/metadata/uid", "value": current["metadata"]["uid"]},
                     {"op": "test", "path": "/metadata/resourceVersion", "value": current["metadata"]["resourceVersion"]},
                     {"op": "add", "path": "/data", "value": self.activation["runtime_data"]}]
            self.record("runtime-configuration", {"status": "applying", "write_attempted": True})
            self.kubectl(["patch", "configmap", "adp-gitlab-runtime", "--type=json", "-p", json.dumps(patch)], label="activation-runtime-apply")
            self.receipt["activation_performed"] = True
        self.record("runtime-configuration", {"status": "passed", "changed": current["data"] != self.activation["runtime_data"]})
        # Deterministic pod-template annotation makes repeated activation converge
        # without creating another rollout when the configuration is unchanged.
        marker = hashlib.sha256(json.dumps(self.activation["runtime_data"], sort_keys=True).encode()).hexdigest()
        for name in self.activation["deployments"]:
            value = json.loads(self.kubectl(["get", "deployment", name, "-o", "json"], label="activation-rollout-owner"))
            require(value["metadata"]["uid"] == self.activation["deployments"][name]["metadata"]["uid"], "Deployment identity changed during activation")
            annotations = value["spec"]["template"]["metadata"].get("annotations", {})
            if annotations.get("adp.io/gitlab-automation-config") != marker:
                patch = [{"op": "test", "path": "/metadata/uid", "value": value["metadata"]["uid"]},
                         {"op": "test", "path": "/metadata/resourceVersion", "value": value["metadata"]["resourceVersion"]},
                         {"op": "add", "path": "/spec/template/metadata/annotations",
                          "value": {**annotations, "adp.io/gitlab-automation-config": marker}}]
                self.record("runtime-rollout-" + name, {"status": "applying", "write_attempted": True})
                self.kubectl(["patch", "deployment", name, "--type=json", "-p", json.dumps(patch)], label="activation-rollout")
                self.receipt["activation_performed"] = True
            self.kubectl(["rollout", "status", "deployment/" + name, "--timeout=300s"], label="activation-rollout-ready")
            expected = self.activation["expected_environment"]
            if name == "bedrockgateway":
                expected = {key: expected[key] for key in ("FEATURE_GITLAB_ENABLED", "ADP_GITLAB_AUTOMATION_TABLE")}
            check = "import json,os,sys; expected=json.loads(sys.argv[1]); assert all(os.getenv(k)==v for k,v in expected.items()), 'GitLab automation environment differs'"
            self.kubectl(["exec", "deployment/" + name, "--", "python", "-c", check, json.dumps(expected)], label="activation-runtime-readback")
            self.record("runtime-rollout-" + name, {"status": "passed", "uid": value["metadata"]["uid"]})
        self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-m", "src.gitlab.home_worker", "--once"], label="activation-reconcile")
        query = """import asyncio,json
from sqlalchemy import text
from src.shared.database import get_session_factory
async def main():
 async with get_session_factory()() as db:
  pending=await db.scalar(text(\"SELECT count(*) FROM products p LEFT JOIN product_gitlab_homes h ON h.tenant_id=p.tenant_id AND h.product_id=p.id LEFT JOIN product_gitlab_automation a ON a.tenant_id=p.tenant_id AND a.product_id=p.id WHERE p.archived_at IS NULL AND p.lifecycle_status != 'retired' AND (h.status IS DISTINCT FROM 'ready' OR a.product_id IS NULL OR (a.enabled AND (a.status != 'ready' OR a.checked_at IS NULL OR a.checked_at < now() - interval '3 minutes')))\"))
  print(json.dumps({'pending_or_failed':pending}))
asyncio.run(main())
"""
        def reconciled():
            value = self.kubectl(["exec", "deployment/gitlab-home-reconciler", "--", "python", "-c", query], label="activation-reconciliation-health")
            return json.loads(value.strip().splitlines()[-1])["pending_or_failed"] == 0
        self.wait_for("selected Product GitLab agents to reconcile", reconciled, timeout=900)
        after = self.runtime_intents()
        require(all(after.get(key) == value for key, value in self.activation["product_intents"].items()),
                "Existing Product automation intent changed during activation")
        final_record, final_phase = self.runtime_worker()
        require(final_record == record and final_phase == phase, "Worker installation changed during GitLab activation")
        final_runtime = json.loads(self.kubectl(["get", "configmap", "adp-gitlab-runtime", "-o", "json"], label="activation-runtime-final"))
        require(final_runtime["metadata"]["uid"] == previous["metadata"]["uid"]
                and final_runtime.get("data") == self.activation["runtime_data"], "GitLab runtime changed during reconciliation")
        self.verify_retained_states()
        import urllib.request
        with urllib.request.urlopen(self.instance.removesuffix("/gitlab") + "/api/health", timeout=30) as response:
            require(json.load(response).get("status") == "healthy", "Gateway is unhealthy after GitLab agent activation")
        self.receipt["activation_performed"] = True
        self.record("runtime-activation", {"status": "passed", "worker_phase": phase,
                                           "existing_product_intents_preserved": True, "model_calls": 0, "agent_triggers": 0})

    def run(self):
        with (self.work / "installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.discover()
            if self.args.dry_run:
                self.receipt["status"] = "dry_run"
            else:
                plan = self.plan_module()
                if self.args.import_existing_iam or self.args.iam_import_manifest:
                    manifest = None
                    if self.args.iam_import_manifest:
                        manifest = json.loads(Path(self.args.iam_import_manifest).read_text())
                        private_json(self.work / "iam-import-selection.json", manifest)
                    imported = self.import_prerequisites(manifest)
                    plan = self.plan_module()  # Never apply the stale create plan.
                    require(all(row["actions"] == ["no-op"] for row in self.contract["policies"]
                                if row["address"] in imported), "Imported policies still have a delta in the fresh plan")
                    self.verify_retained_states()
                if getattr(self.args, "prepare_credentials", False):
                    self.plan_credential_preparation()
                if getattr(self.args, "refresh_native_credentials", False):
                    self.plan_native_credentials_refresh()
                    if self.args.plan_only:
                        self.receipt["status"] = "planned"
                    else:
                        self.apply_native_credentials_refresh()
                        self.receipt["status"] = "complete"
                elif getattr(self.args, "activate_runtime", False):
                    self.plan_runtime_activation()
                    if self.args.plan_only:
                        self.receipt["status"] = "planned"
                    else:
                        self.apply_runtime_activation()
                        self.receipt["status"] = "complete"
                elif self.args.import_only:
                    self.receipt["status"] = "imported"
                    self.receipt["next_stage"] = "Review fresh plan, then re-run without import flags to apply remaining canonical resources"
                elif self.args.plan_only:
                    self.receipt["status"] = "planned"
                else:
                    self.apply_module(plan)
                    if getattr(self.args, "prepare_credentials", False):
                        self.apply_credential_preparation()
                    self.receipt["status"] = "prepared"
                    self.receipt["next_stage"] = (
                        "Record or observe revision-checked Product credential intent, then use the canonical isolated qualification fixture"
                        if getattr(self.args, "prepare_credentials", False) else
                        "Canonical gateway/webhook configuration and qualified worker readiness, then runtime reconciliation and native agent acceptance")
            private_json(self.work / "gitlab-automation-install.json", self.receipt)
            print(f"GitLab automation {self.receipt['status']}: {self.work / 'gitlab-automation-install.json'}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", default="dev")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--work-dir", required=True)
    imports = parser.add_mutually_exclusive_group()
    imports.add_argument("--import-existing-iam", action="store_true", help="Import all missing policies after exact API verification, then re-plan")
    imports.add_argument("--iam-import-manifest", help="Import only the exact reviewed policy subset in this private manifest")
    parser.add_argument("--require-no-iam-changes", action="store_true", help="Refuse apply unless all four role policies are unchanged")
    parser.add_argument("--prepare-credentials", action="store_true", help="Configure only owner-requested bot preparation; requires unchanged IAM and matching gateway source")
    parser.add_argument("--refresh-native-credentials", action="store_true", help="Refresh enrolled native credential readers and reconciler to the verified Gateway image without worker reactivation or infrastructure changes")
    parser.add_argument("--activate-runtime", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-installation-directory", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--import-only", action="store_true", help="Import selected prerequisites and produce a fresh plan without applying infrastructure")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        require(re.fullmatch(r"[0-9]{12}", args.account), "Invalid AWS account")
        require(re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.env), "Invalid environment")
        require(re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", args.region), "Invalid region")
        importing = bool(args.import_existing_iam or args.iam_import_manifest)
        require(not importing or not (args.plan_only or args.dry_run), "IAM imports require execution mode")
        require(not args.import_only or importing, "Import-only requires an explicit IAM import selection")
        require(not args.prepare_credentials or not importing, "Import IAM prerequisites in a separate reviewed stage before credential preparation")
        require(not args.activate_runtime or (args.worker_installation_directory and not args.prepare_credentials and not importing and not args.dry_run),
                "Runtime activation requires the completed canonical worker installation and separate infrastructure preparation")
        require(not args.refresh_native_credentials or not (
            args.prepare_credentials or args.activate_runtime or args.worker_installation_directory or importing or args.import_only or args.dry_run),
            "Native credential refresh is a separate runtime-only maintenance mode; use plan-only to preview")
        if args.prepare_credentials or args.refresh_native_credentials:
            args.require_no_iam_changes = True
        for tool in ("aws", "terraform", "git", *(("kubectl",) if args.prepare_credentials or args.activate_runtime or args.refresh_native_credentials else ())):
            require(shutil.which(tool), f"GitLab automation requires {tool}")
        installer = AutomationInstaller(args, {})
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt.update(status="failed", error_type=type(error).__name__)
            private_json(installer.work / "gitlab-automation-install.json", installer.receipt)
            if hasattr(error, "response"):
                private_json(installer.work / "provider-error.private.json", {"operation": getattr(error, "operation_name", None),
                                                                            "error": error.response.get("Error", {})})
        print(f"GitLab automation failed: {error if isinstance(error, gitlab.InstallError) else type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
