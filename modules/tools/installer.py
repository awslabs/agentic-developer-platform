#!/usr/bin/env python3
"""Prepare the optional customer tools runtime in its original Terraform states.

This owner path does not qualify a release, grant tenant access, or invoke tools.
Every install/retry computes and validates new plans; saved plans are not inputs.
"""

from __future__ import annotations

import argparse
import base64
from copy import deepcopy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules/tools/platform/scripts"
sys.path.insert(0, str(SCRIPTS))
from release_plan import Refused, require, unique_object  # noqa: E402
from install_plan import validate as validate_plan  # noqa: E402
from prepared_runtime import gateway_patch, gateway_readback, validate as validate_runtime  # noqa: E402
import failed_browser_recovery as browser_recovery  # noqa: E402

ROOTS = {"foundation": "modules/tools/platform/bootstrap", "shared": "modules/tools/agentcore/infra",
         "gateway": "modules/tools/platform/infra", "targets": "modules/tools/platform/infra"}
BACKEND = {"foundation": "bootstrap", "shared": "shared", "gateway": "platform", "targets": "platform"}


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def write(path, value):
    """Atomic private journal updates, including before an operation starts."""
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def read(path):
    return json.loads(Path(path).read_text(), object_pairs_hook=unique_object)


def migrate_browser_provider_lock(path, directory):
    """Let normal init select Kubernetes 3.2 without upgrading other providers.

    TF_DATA_DIR does not relocate the configuration's dependency lock. A clean
    checkout upgraded after a failed Browser create can still select 2.x there.
    Retain its exact bytes privately and remove only that obsolete selection;
    Terraform resolves the source constraint and generates the new checksums.
    This never reads or writes Terraform state.
    """
    if not path.exists() and not path.is_symlink():
        return False
    require(path.is_file() and not path.is_symlink(), "regular shared provider lock required")
    before = path.read_bytes()
    blocks = list(re.finditer(
        rb'(?m)^provider "registry\.terraform\.io/hashicorp/kubernetes" \{(?P<body>[^{}]*)^\}\r?\n?', before))
    if len(blocks) != 1:
        return False  # Native init diagnoses a missing, malformed or duplicate selection.
    block = blocks[0]
    versions = re.findall(rb'(?m)^\s*version\s*=\s*"([^"]+)"\s*$', block["body"])
    if len(versions) != 1 or not re.fullmatch(rb"2\.[0-9]+\.[0-9]+", versions[0]):
        return False
    backup = directory / "dependency-lock.before.hcl"
    with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(before)
    after = before[:block.start()] + before[block.end():]
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, path.stat().st_mode & 0o777), "wb") as stream:
        stream.write(after)
        stream.flush()
        os.fsync(stream.fileno())
    require(path.read_bytes() == before, "shared provider lock changed during migration")
    os.replace(temporary, path)
    return True


def comparable_state(state):
    """Terraform emits its unordered check maps as arrays on each state pull.

    Normalize only those arrays; preserve their values, duplicates, and every
    other state field so real changes still refuse the freshly planned apply.
    The original snapshots stay untouched for reconciliation.
    """
    value = deepcopy(state)
    if isinstance(value, dict) and isinstance(value.get("check_results"), list):
        for check in value["check_results"]:
            if isinstance(check, dict) and isinstance(check.get("objects"), list):
                check["objects"].sort(key=encoded)
        value["check_results"].sort(key=encoded)
    return value


def configuration(value):
    require(isinstance(value, dict) and set(value) == {
        "version", "aws_profile", "account", "region", "environment", "source_revision",
        "backends", "core", "repositories", "runtime", "deployment_verifier_role_arn",
    }, "unexpected customer tools configuration fields")
    require(type(value["version"]) is int and value["version"] == 1, "unsupported installer configuration")
    account, region, environment = (value[key] for key in ("account", "region", "environment"))
    require(isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)
            and region == "us-east-1" and environment in {"dev", "prod"},
            "Browser, Search and Answers installer requires explicit account and us-east-1")
    require(isinstance(value["aws_profile"], str) and re.fullmatch(r"[A-Za-z0-9_.-]+", value["aws_profile"])
            and isinstance(value["source_revision"], str) and re.fullmatch(r"[a-f0-9]{40}", value["source_revision"]),
            "explicit profile and reviewed source revision required")
    require(isinstance(value["deployment_verifier_role_arn"], str) and re.fullmatch(
        rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]{{1,512}}", value["deployment_verifier_role_arn"]),
        "explicit same-account deployment verifier role required")
    backends = value["backends"]
    require(isinstance(backends, dict) and set(backends) == {"bootstrap", "shared", "platform"},
            "all three original tools backends are required")
    for name, backend in backends.items():
        require(isinstance(backend, dict) and {"bucket", "key", "region", "encrypt"} <= backend.keys()
                <= {"bucket", "key", "region", "encrypt", "dynamodb_table", "use_lockfile"},
                "explicit original locked S3 backend required")
        require(isinstance(backend["bucket"], str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", backend["bucket"])
                and backend["region"] == region and backend["encrypt"] is True,
                "backend target or encryption mismatch")
        require(backend.get("use_lockfile") is True or isinstance(backend.get("dynamodb_table"), str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", backend["dynamodb_table"]), "backend locking required")
        expected = f"tools/{name}/{environment}.tfstate"
        require(backend["key"] == expected if name != "shared" else (
            isinstance(backend["key"], str) and re.fullmatch(r"tools/agentcore/[A-Za-z0-9_./-]+\.tfstate", backend["key"])
            and ".." not in backend["key"]), "original tools backend key required; no alternate-state install")
    require(len({(b["bucket"], b["key"]) for b in backends.values()}) == 3, "backend addresses must be distinct")
    core = value["core"]
    require(isinstance(core, dict) and set(core) == {"cluster", "oidc_provider_arn", "rest_api_id", "api_stage", "browser_namespace"},
            "explicit existing core bindings required")
    for field, pattern in {
        "cluster": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", "rest_api_id": r"[a-z0-9]{1,20}",
        "api_stage": r"[A-Za-z0-9_-]{1,128}", "browser_namespace": r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]",
        "oidc_provider_arn": rf"arn:aws:iam::{account}:oidc-provider/oidc\.eks\.{region}\.amazonaws\.com/id/[A-Za-z0-9]+",
    }.items():
        require(isinstance(core[field], str) and re.fullmatch(pattern, core[field]), "invalid core reference")
    require(core["browser_namespace"] not in {"default", "kube-system", "kube-public", "kube-node-lease"},
            "explicit application Browser namespace required")
    repos = value["repositories"]
    require(isinstance(repos, dict) and set(repos) == {"lambda", "browser", "create"}
            and type(repos["create"]) is bool, "explicit image repository ownership required")
    require(all(isinstance(repos[key], str) and re.fullmatch(r"[a-z0-9][a-z0-9_./-]+", repos[key])
                and ".." not in repos[key] for key in ("lambda", "browser"))
            and repos["lambda"] != repos["browser"] and "adp-tools-facade" not in (repos["lambda"], repos["browser"]),
            "two distinct selected shared repositories required")
    runtime = value["runtime"]
    require(isinstance(runtime, dict) and set(runtime) == {"browser_session_seconds", "browser_admission", "search_admission"}
            and type(runtime["browser_session_seconds"]) is int and 1 <= runtime["browser_session_seconds"] <= 1800
            and all(type(runtime[key]) is bool for key in ("browser_admission", "search_admission")),
            "explicit bounded runtime selections required")
    return deepcopy(value)


def deployment_verifier(config, identity, role):
    """Bind the configured IAM role to this exact STS session, including RoleId."""
    arn, account = config["deployment_verifier_role_arn"], config["account"]
    name = arn.rsplit("/", 1)[1]
    prefix = f"arn:aws:sts::{account}:assumed-role/{name}/"
    session_arn = identity.get("Arn", "")
    require(identity.get("Account") == account and session_arn.startswith(prefix),
            "deployment verifier differs from current STS account or role")
    session = session_arn.removeprefix(prefix)
    require(re.fullmatch(r"[A-Za-z0-9_+=,.@-]{2,64}", session) and role.get("Arn") == arn
            and role.get("RoleName") == name and isinstance(role.get("RoleId"), str) and bool(role["RoleId"])
            and identity.get("UserId") == f"{role['RoleId']}:{session}",
            "deployment verifier RoleId/session differs from IAM readback")
    return {"role_arn": arn, "role_id": role["RoleId"], "session_arn": session_arn, "user_id": identity["UserId"]}


def state_resource(state, address):
    matches = []
    for resource in (state or {}).get("resources", []):
        if resource.get("mode") != "managed":
            continue
        base = f"{resource['type']}.{resource['name']}"
        if resource.get("module"):
            base = f"{resource['module']}.{base}"
        for instance in resource.get("instances", []):
            index = f"[{json.dumps(instance['index_key'])}]" if "index_key" in instance else ""
            if base + index == address:
                require(not instance.get("deposed"), "deposed resource requires original-state recovery")
                matches.append(instance.get("attributes", {}))
    require(len(matches) <= 1, "ambiguous original resource ownership")
    return matches[0] if matches else None


class Installer:
    def __init__(self, config, work, *, recovery=None):
        self.config = configuration(config)
        self.work = Path(work).absolute()
        require(not self.work.is_symlink() and not self.work.is_relative_to(ROOT), "private external work directory required")
        self.work.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.work.chmod(0o700)
        self.lock = (self.work / "lock").open("a")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("another installer owns this operation directory") from None
        config_path = self.work / "config.json"
        if config_path.exists():
            require(read(config_path) == self.config, "resume inputs/source differ from original operation")
        else:
            require(set(p.name for p in self.work.iterdir()) == {"lock"}, "new operation directory required")
            write(config_path, self.config)
        self.env = {key: val for key, val in os.environ.items()
                    if not key.startswith(("AWS_", "TF_", "KUBE_", "ADP_", "GITHUB_"))
                    and key not in {"KUBECONFIG", "ROLLBACK_TO_VERSION", "TOOLS_INTERCEPTOR_FUNCTION_NAME"}}
        self.env.update(AWS_PROFILE=self.config["aws_profile"], AWS_REGION=self.config["region"],
                        AWS_DEFAULT_REGION=self.config["region"], AWS_PAGER="", TF_IN_AUTOMATION="true")
        self.owner = digest(encoded({key: self.config[key] for key in ("account", "region", "environment", "backends", "core")}))
        self.attempt = self.work / ("attempt-" + uuid.uuid4().hex)
        self.attempt.mkdir(mode=0o700)
        self.states = {}
        self.gateway = None
        self.recovery = read(recovery) if recovery is not None else None
        self.recovered_browser_uid = None
        recovery_journal = self.work / "failed-browser-state-recovery.private.json"
        if recovery_journal.exists():
            saved = read(recovery_journal)
            require(saved.get("status") == "state_recovered", "uncertain Browser state recovery requires original-owner reconciliation")
            require(saved.get("source_revision") == self.config["source_revision"]
                    and saved.get("backend") == self.config["backends"]["shared"]
                    and isinstance(saved.get("deployment_uid"), str) and bool(saved["deployment_uid"]),
                    "recovered Browser journal differs from original operation")
            self.recovered_browser_uid = saved["deployment_uid"]
        if self.recovery is not None:
            path = self.work / "failed-browser-recovery-input.private.json"
            require(not path.exists() or read(path) == self.recovery, "original recovery input changed")
            write(path, self.recovery)

    def browser_observation(self):
        name = f"adp-{self.config['environment']}-shared-tools-browser"
        namespace = self.config["core"]["browser_namespace"]
        result = {}
        for key, kind in (("deployment", "deployment"), ("pods", "pods"), ("replicasets", "replicasets")):
            selection = [name] if key == "deployment" else ["-l", "app.kubernetes.io/name=" + name]
            result[key] = json.loads(self.run(["kubectl", "get", kind, *selection, "-n", namespace, "-o", "json"]))
        sets = result["replicasets"].get("items", [])
        require(len(sets) == 1, "first-create recovery requires one original ReplicaSet")
        result["events"] = json.loads(self.run(["kubectl", "get", "events", "-n", namespace,
                                               "--field-selector", "involvedObject.uid=" + sets[0]["metadata"]["uid"], "-o", "json"]))
        return result

    def recover_browser(self, directory, env, before, plan, variables, *, apply):
        """Clear one proven failed-create taint; never execute its replacement plan."""
        journal = self.work / "failed-browser-state-recovery.private.json"
        require(not journal.exists(), "state recovery already attempted; reconcile its receipt before retry without the recovery flag")
        original_work = Path(self.recovery["original_stage_directory"]).parent.parent
        require(original_work != self.work, "recovery requires a new operation directory")
        with (original_work / "lock").open("r") as old_lock:
            try:
                fcntl.flock(old_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("original failed installer is still running") from None
            verifier = read(self.attempt / "deployment-verifier.private.json")
            proof = browser_recovery.review(self.recovery, self.config, verifier, before, plan, variables,
                                            comparable=comparable_state)
            observed = self.browser_observation()
            write(directory / "recovery-live.before.private.json", observed)
            proof.update(browser_recovery.live_proof(self.recovery, self.config, **observed))
            result = {**proof, "status": "recovery_planned", "qualification_status": "not_run",
                      "operation": "state-only untaint then new no-delete plan", "replacement_plan_never_applied": True,
                      "plan_sha256": digest((directory / "plan.tfplan").read_bytes()),
                      "source_revision": self.config["source_revision"], "backend": self.config["backends"]["shared"]}
            write(directory / "recovery-review.private.json", result)
            if not apply:
                return result
            self.source()
            identity = self.aws("sts", "get-caller-identity")
            role = self.aws("iam", "get-role", "--role-name", self.config["deployment_verifier_role_arn"].rsplit("/", 1)[1])["Role"]
            current_verifier = deployment_verifier(self.config, identity, role)
            require(current_verifier["role_id"] == verifier["role_id"], "recovery operator changed")
            current = self.state("shared", env)
            require(comparable_state(current) == comparable_state(before), "state changed after recovery plan")
            browser_recovery.review(self.recovery, self.config, current_verifier, current, plan, variables,
                                    comparable=comparable_state)
            latest = self.browser_observation()
            write(directory / "recovery-live.recheck.private.json", latest)
            browser_recovery.live_proof(self.recovery, self.config, **latest)
            require(digest((directory / "plan.tfplan").read_bytes()) == result["plan_sha256"], "recovery preview artifact changed")
            result["status"] = "untaint_started"
            write(journal, result)
            try:
                self.tf("shared", env, "untaint", "-lock-timeout=0s", browser_recovery.BROWSER)
            finally:
                after = self.state("shared", env)
                write(directory / "recovery-state.after.private.json", after)
                self.states["shared"] = after
            browser_recovery.state_only(before, after, comparable=comparable_state)
            latest = self.browser_observation()
            write(directory / "recovery-live.after.private.json", latest)
            browser_recovery.live_proof(self.recovery, self.config, **latest)
            result.update(status="state_recovered", after_serial=after["serial"], deployment_uid_preserved=True)
            write(journal, result)
            self.recovered_browser_uid = proof["deployment_uid"]
            self.recovery = None
        # This calls plan again and retains every normal retained-resource and
        # no-delete check. The tainted preview cannot reach Terraform apply.
        return self.stage("shared", variables, apply=True)

    def run(self, args, *, env=None, timeout=1200, missing=None):
        result = subprocess.run(args, cwd=ROOT, env=env or self.env, capture_output=True, timeout=timeout, check=False)
        with (self.attempt / "commands.private.log").open("ab") as log:
            log.write(encoded({"command": args, "exit_code": result.returncode}))
            log.write(result.stdout + result.stderr + b"\n")
        if result.returncode and missing and missing.encode() in result.stderr:
            return None
        require(result.returncode == 0, "command failed; inspect private attempt log and preserve state")
        return result.stdout

    def aws(self, *args, missing=None):
        raw = self.run(["aws", *args, "--region", self.config["region"], "--output", "json"], timeout=120, missing=missing)
        return None if raw is None else json.loads(raw or b"{}")

    def source(self):
        require(self.run(["git", "rev-parse", "HEAD"]).decode().strip() == self.config["source_revision"], "source revision changed")
        require(not self.run(["git", "status", "--porcelain", "--untracked-files=no"]).strip(), "clean committed source required")
        for module in set(ROOTS.values()):
            tracked = set(self.run(["git", "ls-files", module]).decode().splitlines())
            for path in (ROOT / module).iterdir():
                if path.name.endswith((".tf", ".tf.json", ".tfvars", ".tfvars.json")):
                    require(str(path.relative_to(ROOT)) in tracked and not path.is_symlink(), "unreviewed Terraform source or variables")
                require(path.name not in {"terraform.tfvars", "terraform.tfvars.json"}
                        and not path.name.endswith((".auto.tfvars", ".auto.tfvars.json")), "ambient Terraform inputs forbidden")

    def target(self):
        c = self.config
        actual = self.aws("sts", "get-caller-identity")
        require(actual.get("Account") == c["account"] and actual.get("Arn", "").startswith(f"arn:aws:sts::{c['account']}:assumed-role/"),
                "selected profile must assume a role in the confirmed account")
        write(self.attempt / "identity.json", actual)
        selected_role = self.aws("iam", "get-role", "--role-name", c["deployment_verifier_role_arn"].rsplit("/", 1)[1])["Role"]
        write(self.attempt / "deployment-verifier.private.json", deployment_verifier(c, actual, selected_role))
        for bucket in {backend["bucket"] for backend in c["backends"].values()}:
            self.aws("s3api", "head-bucket", "--bucket", bucket, "--expected-bucket-owner", c["account"])
            require(self.aws("s3api", "get-bucket-versioning", "--bucket", bucket).get("Status") == "Enabled", "versioned original backend required")
        cluster = self.aws("eks", "describe-cluster", "--name", c["core"]["cluster"])["cluster"]
        require(cluster.get("arn") == f"arn:aws:eks:{c['region']}:{c['account']}:cluster/{c['core']['cluster']}"
                and cluster.get("status") == "ACTIVE"
                and c["core"]["oidc_provider_arn"] == f"arn:aws:iam::{c['account']}:oidc-provider/{cluster['identity']['oidc']['issuer'].removeprefix('https://')}",
                "existing EKS account/OIDC mismatch")
        self.aws("apigateway", "get-rest-api", "--rest-api-id", c["core"]["rest_api_id"])
        self.aws("apigateway", "get-stage", "--rest-api-id", c["core"]["rest_api_id"], "--stage-name", c["core"]["api_stage"])
        # These are retained core roles, never installer-owned imports.
        for role in (f"adp-{c['environment']}-role-tools-facade", f"adp-{c['environment']}-role-tools-reconciler"):
            require(self.aws("iam", "get-role", "--role-name", role)["Role"]["Arn"] == f"arn:aws:iam::{c['account']}:role/{role}",
                    "required core role missing or foreign")
        kubeconfig = self.attempt / "kubeconfig"
        self.run(["aws", "eks", "update-kubeconfig", "--name", c["core"]["cluster"], "--region", c["region"],
                  "--kubeconfig", str(kubeconfig)])
        self.env.update(KUBECONFIG=str(kubeconfig), KUBE_CONFIG_PATH=str(kubeconfig))
        for namespace in {"adp-gateway", c["core"]["browser_namespace"]}:
            self.run(["kubectl", "get", "namespace", namespace, "-o", "name"])

    def initialize(self, stage, directory):
        directory.mkdir(mode=0o700)
        backend = {**self.config["backends"][BACKEND[stage]], "allowed_account_ids": [self.config["account"]]}
        write(directory / "backend.json", backend)
        env = {**self.env, "TF_DATA_DIR": str(directory / "terraform-data"), "TF_CLI_CONFIG_FILE": str(directory / "terraform.rc")}
        (directory / "terraform.rc").write_text("disable_checkpoint = true\n")
        provider_lock = ROOT / ROOTS[stage] / ".terraform.lock.hcl"
        migrated = stage == "shared" and migrate_browser_provider_lock(provider_lock, directory)
        self.tf(stage, env, "init", "-input=false", "-no-color", "-reconfigure", f"-backend-config={directory / 'backend.json'}")
        if migrated:
            after = directory / "dependency-lock.after.hcl"
            with os.fdopen(os.open(after, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(provider_lock.read_bytes())
        self.tf(stage, env, "validate", "-no-color")
        return env

    def tf(self, stage, env, *args):
        return self.run(["terraform", f"-chdir={ROOT / ROOTS[stage]}", *args], env=env)

    def state(self, stage, env):
        backend = self.config["backends"][BACKEND[stage]]
        inventory = self.aws("s3api", "list-objects-v2", "--bucket", backend["bucket"], "--prefix", backend["key"],
                             "--expected-bucket-owner", self.config["account"])
        exists = any(item["Key"] == backend["key"] for item in inventory.get("Contents", []))
        if not exists:
            return None
        state = json.loads(self.tf(stage, env, "state", "pull"))
        require(state.get("lineage") and type(state.get("serial")) is int, "original state unreadable")
        return state

    def load_states(self):
        for stage in ("foundation", "shared", "targets"):
            directory = self.attempt / ("read-" + stage)
            env = self.initialize(stage, directory)
            self.states[BACKEND[stage]] = self.state(stage, env)
            write(directory / "state.private.json", self.states[BACKEND[stage]])
        self.read_gateway()

    def read_gateway(self):
        c = self.config
        owned = state_resource(self.states.get("platform"), "aws_bedrockagentcore_gateway.tools")
        gateways = self.aws("bedrock-agentcore-control", "list-gateways").get("items", [])
        matching = [item for item in gateways if item.get("name") == "adp-tools"]
        if owned is None:
            require(not matching, "tools gateway exists outside original state; ownership review required")
            self.gateway = None
            return
        require(len(matching) == 1 and matching[0].get("gatewayId") == owned.get("gateway_id"), "gateway ownership collision")
        identifier = owned.get("gateway_id")
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier), "missing original gateway ID")
        actual = self.wait_gateway(identifier)
        for field, api in (("gateway_id", "gatewayId"), ("gateway_arn", "gatewayArn"), ("gateway_url", "gatewayUrl")):
            require(owned.get(field) == actual.get(api), "original gateway state differs from AWS")
        require(owned["gateway_arn"] == f"arn:aws:bedrock-agentcore:{c['region']}:{c['account']}:gateway/{identifier}",
                "original gateway belongs to another account")
        self.gateway = {key: owned[key] for key in ("gateway_id", "gateway_arn", "gateway_url")}
        write(self.attempt / "gateway.private.json", actual)

    def wait_gateway(self, identifier):
        for _ in range(120):
            value = self.aws("bedrock-agentcore-control", "get-gateway", "--gateway-identifier", identifier)
            if value.get("status") == "READY":
                return value
            require(value.get("status") in {"CREATING", "UPDATING"}, "gateway failed; retain original operation for recovery")
            time.sleep(10)
        raise Refused("gateway still pending; resume its original operation")

    def foundation_vars(self):
        c, core = self.config, self.config["core"]
        account, region, env = c["account"], c["region"], c["environment"]
        shared = state_resource(self.states.get("shared"), "aws_lambda_function.service[0]")
        browser = state_resource(self.states.get("shared"), "aws_iam_role.browser_service[0]")
        # Preserve actual grants on resume, even before the first new stage.
        return {
            "aws_account_id": account, "aws_region": region, "environment": env,
            "create_facade_role": False, "tools_facade_role_arn": f"arn:aws:iam::{account}:role/adp-{env}-role-tools-facade",
            "eks_oidc_provider_arn": core["oidc_provider_arn"], "state_bucket": c["backends"]["bootstrap"]["bucket"],
            "gateway_internal_api_execution_arn": f"arn:aws:execute-api:{region}:{account}:{core['rest_api_id']}/{core['api_stage']}",
            "gateway_arn": self.gateway["gateway_arn"] if self.gateway else "", "enable_interceptor": True,
            "interceptor_lambda_arn": f"arn:aws:lambda:{region}:{account}:function:adp-tools-{env}-interceptor:live" if shared else "",
            "interceptor_execution_role_arn": f"arn:aws:iam::{account}:role/adp-tools-{env}-interceptor" if shared else "",
            "shared_tools_function_name": f"adp-{env}-shared-tools-shared",
            "tools_browser_consumer_role_arn": browser["arn"] if browser else "",
            "enable_shared_tools_build": True, "shared_tools_build_bucket": c["backends"]["bootstrap"]["bucket"],
            "shared_tools_lambda_repository": c["repositories"]["lambda"],
            "shared_tools_browser_repository": c["repositories"]["browser"],
            "create_shared_tools_repositories": c["repositories"]["create"],
        }

    def output(self, name):
        output = (self.states.get("bootstrap") or {}).get("outputs", {}).get(name, {}).get("value")
        require(isinstance(output, str) and bool(output), "verified foundation output missing")
        return output

    def shared_vars(self, images, *, admission=False):
        c, core = self.config, self.config["core"]
        account, region, env = c["account"], c["region"], c["environment"]
        api = f"arn:aws:execute-api:{region}:{account}:{core['rest_api_id']}"
        current = state_resource(self.states.get("shared"), "aws_lambda_function.service[0]")
        values = (current or {}).get("environment", [{}])[0].get("variables", {})
        # A retry never pauses an already-admitted original runtime implicitly.
        browser = c["runtime"]["browser_admission"] if admission else values.get("ADP_GATEWAY_BROWSER_READY") == "true"
        search = c["runtime"]["search_admission"] if admission else values.get("ADP_WEBSEARCH_ENABLED") == "true"
        return {
            "aws_account_id": account, "aws_region": region, "name": f"adp-{env}-shared-tools",
            "enabled": True, "image_uri": images["lambda"], "browser_service_image": images["browser"],
            "rest_api_id": core["rest_api_id"], "api_execution_arn": api, "stage_name": core["api_stage"],
            "authority_endpoint": self.auth_base() + "/internal/v1/agent/task",
            "authority_invoke_arns": [f"{api}/{core['api_stage']}/POST/internal/v1/agent/task/{name}" for name in ("artifact", "tool-authorize")],
            "browser_http_enabled": True, "browser_gateway_ready": browser, "browser_admission_enabled": browser,
            "browser_session_seconds": c["runtime"]["browser_session_seconds"], "browser_namespace": core["browser_namespace"],
            "browser_oidc_provider_arn": core["oidc_provider_arn"],
            "browser_oidc_issuer": "https://" + core["oidc_provider_arn"].split("oidc-provider/", 1)[1],
            "websearch_create_gateway": True, "websearch_enabled": search, "webanswer_enabled": True,
            "code_interpreter_enabled": False, "retain_legacy_routes": False, "retain_legacy_api_routes": False,
            "tools_assertion_key_arn": self.output("assertion_signing_key_arn"),
            "tools_facade_role_arn": self.output("facade_role_arn"),
            "tools_reconciler_key_arn": self.output("reconciler_signing_key_arn"),
            "tools_reconciler_role_arn": f"arn:aws:iam::{account}:role/adp-{env}-role-tools-reconciler",
        }

    def platform_vars(self):
        c, env = self.config, self.config["environment"]
        return {"aws_account_id": c["account"], "aws_region": c["region"], "environment": env,
                "tools_facade_role_arn": self.output("facade_role_arn"),
                "gateway_role_arn": self.output("gateway_role_arn"), "gateway_kms_key_arn": self.output("gateway_kms_key_arn"),
                "assertion_signing_key_arn": self.output("assertion_signing_key_arn"),
                "interceptor_execution_role_arn": self.output("interceptor_execution_role_arn"),
                "interceptor_lambda_arn": self.output("interceptor_function_arn") + ":live",
                "gateway_primary_verifier_role_arn": c["deployment_verifier_role_arn"],
                "shared_tools_function_name": f"adp-{env}-shared-tools-shared"}

    def stage(self, name, variables, *, apply):
        self.source()
        require(self.aws("sts", "get-caller-identity")["Account"] == self.config["account"], "profile target changed")
        directory = self.attempt / (name + "-" + uuid.uuid4().hex)
        env = self.initialize(name, directory)
        before = self.state(name, env)
        write(directory / "before.private.json", before)
        write(directory / "variables.tfvars.json", variables)
        plan_path = directory / "plan.tfplan"
        args = ["plan", "-input=false", "-no-color", f"-var-file={directory / 'variables.tfvars.json'}", f"-out={plan_path}"]
        if name == "gateway":
            args.append("-target=aws_bedrockagentcore_gateway.tools")
        self.tf(name, env, *args)
        plan = json.loads(self.tf(name, env, "show", "-json", str(plan_path)))
        write(directory / "plan.private.json", plan)
        if name == "shared":
            self.run([sys.executable, str(ROOT / "modules/tools/agentcore/infra/retained_plan.py"), str(directory / "plan.private.json")])
            if self.recovery is not None:
                return self.recover_browser(directory, env, before, plan, variables, apply=apply)
        result = validate_plan(plan, stage=name, variables=variables, gateway=self.gateway)
        result.update(plan_sha256=digest(plan_path.read_bytes()), source_revision=self.config["source_revision"],
                      backend=self.config["backends"][BACKEND[name]], status="planned")
        write(directory / "review.json", result)
        if apply:
            # Only this process can apply its just-produced, reviewed plan.
            # Any interrupted process starts here again with a fresh plan.
            self.source()
            require(self.aws("sts", "get-caller-identity")["Account"] == self.config["account"], "profile target changed")
            require(comparable_state(self.state(name, env)) == comparable_state(before), "state changed after fresh plan")
            require(digest(plan_path.read_bytes()) == result["plan_sha256"], "fresh plan artifact changed")
            if name == "shared" and self.recovered_browser_uid is not None:
                change = browser_recovery.one_browser(plan)["change"]
                require(all(change[side]["metadata"][0].get("uid") == self.recovered_browser_uid
                            for side in ("before", "after")), "fresh plan changed recovered Browser UID")
                actual = json.loads(self.run(["kubectl", "get", "deployment",
                                              f"adp-{self.config['environment']}-shared-tools-browser", "-n",
                                              self.config["core"]["browser_namespace"], "-o", "json"]))
                write(directory / "recovered-browser.before-apply.private.json", actual)
                require(actual["metadata"].get("uid") == self.recovered_browser_uid
                        and not actual["metadata"].get("deletionTimestamp"), "live recovered Browser changed before apply")
            result["status"] = "applying"
            write(directory / "review.json", result)
            try:
                self.tf(name, env, "apply", "-input=false", "-no-color", str(plan_path))
            finally:
                # Never remove/import state as a response to a partial apply.
                after = self.state(name, env)
                write(directory / "after.private.json", after)
                if before is not None:
                    require(after is not None and after["lineage"] == before["lineage"]
                            and after["serial"] >= before["serial"], "original state lineage changed")
                self.states[BACKEND[name]] = after
            result["status"] = "applied"
            write(directory / "review.json", result)
            if name == "shared" and self.recovered_browser_uid is not None:
                actual = json.loads(self.run(["kubectl", "get", "deployment",
                                              f"adp-{self.config['environment']}-shared-tools-browser", "-n",
                                              self.config["core"]["browser_namespace"], "-o", "json"]))
                write(directory / "recovered-browser.after.private.json", actual)
                require(actual["metadata"]["uid"] == self.recovered_browser_uid, "recovered Browser Deployment UID changed")
        return result

    def image(self, repository, tag):
        c = self.config
        repo = self.aws("ecr", "describe-repositories", "--repository-names", repository)["repositories"][0]
        require(repo.get("registryId") == c["account"] and repo.get("repositoryName") == repository
                and repo.get("imageTagMutability") == "IMMUTABLE", "selected repository must be same-account and immutable")
        result = self.aws("ecr", "describe-images", "--repository-name", repository, "--image-ids", f"imageTag={tag}",
                          missing="ImageNotFoundException")
        if result is None:
            return None
        images = result.get("imageDetails", [])
        require(len(images) == 1 and tag in images[0].get("imageTags", [])
                and re.fullmatch(r"sha256:[a-f0-9]{64}", images[0].get("imageDigest", "")), "invalid source image readback")
        return f"{c['account']}.dkr.ecr.{c['region']}.amazonaws.com/{repository}@{images[0]['imageDigest']}"

    def build(self, kind):
        c = self.config
        project = self.output("facade_build_project_name" if kind == "facade" else "shared_tools_build_project_name")
        path = self.work / (kind + "-build.json")
        bucket = c["backends"]["bootstrap"]["bucket"]
        if path.exists():
            request = read(path)
        else:
            token = uuid.uuid4().hex
            request = {"project": project, "source": f"{bucket}/codebuild/src/{project}/{c['source_revision']}-{token}.zip",
                       "token": token, "status": "prepared", "build_id": None}
            write(path, request)
        require(request["project"] == project, "build project changed")
        if request["status"] == "starting" and not request["build_id"]:
            # Lost start response: locate the original unique source, never start
            # a second job on an uncertain response or on an empty inventory.
            ids = self.aws("codebuild", "list-builds-for-project", "--project-name", project).get("ids", [])
            matches = []
            for start in range(0, len(ids), 100):
                builds = self.aws("codebuild", "batch-get-builds", "--ids", *ids[start:start + 100]).get("builds", [])
                matches.extend(build for build in builds if build.get("source", {}).get("location") == request["source"])
            require(len(matches) == 1, "uncertain original build start; inspect original project, do not replay")
            request["build_id"] = matches[0]["id"]
            write(path, request)
        if request["status"] == "prepared":
            self.source()
            archive = self.attempt / f"{kind}-source.zip"
            self.run(["git", "archive", "--format=zip", "-o", str(archive), c["source_revision"]])
            self.run(["aws", "s3", "cp", "--only-show-errors", str(archive), "s3://" + request["source"]])
            values = {"ADP_SOURCE_SHA": c["source_revision"]}
            if kind == "shared":
                registry = f"{c['account']}.dkr.ecr.{c['region']}.amazonaws.com"
                values.update(BUILD_MODE="apply", EXPECTED_AWS_ACCOUNT_ID=c["account"],
                              LAMBDA_REPO=f"{registry}/{c['repositories']['lambda']}", BROWSER_REPO=f"{registry}/{c['repositories']['browser']}",
                              STATE_BUCKET=bucket, ARTIFACT_KEY=f"codebuild/artifacts/shared-agentcore-tools/{request['token']}.env")
            request["status"] = "starting"
            write(path, request)
            response = self.aws("codebuild", "start-build", "--project-name", project, "--source-type-override", "S3",
                                "--source-location-override", request["source"], "--idempotency-token", request["token"],
                                "--environment-variables-override", json.dumps([
                                    {"name": key, "value": value, "type": "PLAINTEXT"} for key, value in values.items()]))
            request["build_id"] = response["build"]["id"]
            write(path, request)
        for _ in range(240):
            build = self.aws("codebuild", "batch-get-builds", "--ids", request["build_id"])["builds"][0]
            require(build.get("projectName") == project and build.get("source", {}).get("location") == request["source"],
                    "original build binding mismatch")
            request["status"] = build["buildStatus"]
            write(path, request)
            if request["status"] == "SUCCEEDED":
                return
            require(request["status"] == "IN_PROGRESS", "original build failed; review before a new operation")
            time.sleep(15)
        raise Refused("original build pending; resume this operation directory")

    def images(self, *, build):
        c = self.config
        tags = {"lambda": "source-" + c["source_revision"], "browser": "source-" + c["source_revision"] + "-browser",
                "facade": c["source_revision"]}
        repos = {**c["repositories"], "facade": "adp-tools-facade"}
        images = {key: self.image(repos[key], tag) for key, tag in tags.items()}
        if build:
            for kind, keys in (("shared", ("lambda", "browser")), ("facade", ("facade",))):
                if any(not images[key] for key in keys):
                    self.build(kind)
                    images.update({key: self.image(repos[key], tags[key]) for key in keys})
        require(all(images.values()), "reviewed immutable source images missing; install/build foundation first")
        write(self.attempt / "images.json", images)
        return images

    def interceptor(self, *, deploy):
        path = ROOT / "modules/tools/interceptor/package.py"
        spec = importlib.util.spec_from_file_location("interceptor_package", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        archive = self.attempt / "interceptor.zip"
        module.build(archive)
        code_hash = base64.b64encode(hashlib.sha256(archive.read_bytes()).digest()).decode()
        name = self.output("interceptor_function_name")
        alias = self.aws("lambda", "get-alias", "--function-name", name, "--name", "live", missing="ResourceNotFoundException")
        if alias:
            require(not alias.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "weighted interceptor alias requires owner review")
            require(alias.get("AliasArn") == self.output("interceptor_function_arn") + ":live"
                    and re.fullmatch(r"[1-9][0-9]*", alias.get("FunctionVersion", "")), "interceptor alias identity mismatch")
            existing = self.aws("lambda", "get-function", "--function-name", name, "--qualifier", alias["FunctionVersion"])
            if existing["Configuration"]["CodeSha256"] == code_hash:
                actual = existing["Configuration"]
                require(actual.get("FunctionArn") == self.output("interceptor_function_arn") + ":" + alias["FunctionVersion"]
                        and actual.get("Role") == self.output("interceptor_execution_role_arn")
                        and actual.get("Runtime") == "python3.12" and actual.get("Handler") == "tools_interceptor.handler.handler"
                        and actual.get("State") == "Active" and actual.get("LastUpdateStatus") == "Successful"
                        and actual.get("Environment", {}).get("Error") is None
                        and actual.get("Environment", {}).get("Variables", {}).get("ADP_TOOLS_FACADE_ROLE_ARN") == self.output("facade_role_arn")
                        and actual.get("Environment", {}).get("Variables", {}).get("ADP_TOOLS_ASSERTION_KEY_ARN") == self.output("assertion_signing_key_arn"),
                        "interceptor runtime authority differs from verified foundation")
                write(self.attempt / "interceptor.json", {"version": alias["FunctionVersion"], "code_sha256": code_hash})
                return
        require(deploy, "verified interceptor must be published before planning gateway/targets")
        # An uncertain publish is recoverable via its numbered version/alias;
        # never call the publisher a second time without owner reconciliation.
        journal = self.work / "interceptor-operation.json"
        require(not journal.exists(), "interceptor publish interrupted or changed; inspect original version/alias before retry")
        write(journal, {"status": "publishing", "code_sha256": code_hash})
        env = {**self.env, "TOOLS_INTERCEPTOR_FUNCTION_NAME": name, "ACCOUNT_ID": self.config["account"],
               "ADP_TOOLS_RELEASE_DIR": str(self.attempt / "interceptor")}
        self.run(["bash", "modules/tools/interceptor/deploy.sh", "--interceptor"], env=env)
        receipt = read(self.attempt / "interceptor/release.json")
        require(receipt["code_sha256"] == code_hash, "published interceptor source mismatch")
        write(journal, {"status": "published", **receipt})
        self.interceptor(deploy=False)

    def auth_base(self):
        c, core = self.config, self.config["core"]
        return f"https://{core['rest_api_id']}.execute-api.{c['region']}.amazonaws.com/{core['api_stage']}"

    def runtime(self, images):
        require(self.gateway is not None, "real gateway required for runtime preparation")
        c = self.config
        binding = validate_runtime({
            "version": 1, "status": "prepared", "qualification_status": "not_run", "owner": self.owner,
            **{key: c[key] for key in ("account", "region", "environment", "source_revision")},
            "cluster": c["core"]["cluster"], **self.gateway, "gateway_role_arn": self.output("gateway_role_arn"),
            "gateway_kms_key_arn": self.output("gateway_kms_key_arn"), "interceptor_lambda_arn": self.output("interceptor_function_arn") + ":live",
            "assertion_key_arn": self.output("assertion_signing_key_arn"), "reconciler_key_arn": self.output("reconciler_signing_key_arn"),
            "facade_role_arn": self.output("facade_role_arn"), "execution_table": f"adp-tools-{c['environment']}-executions",
            "auth_base": self.auth_base(), "facade_image": images["facade"],
        })
        gateway_readback(binding, self.wait_gateway(self.gateway["gateway_id"]))
        path = self.attempt / "prepared-bindings.private.json"
        write(path, binding)
        env = {**self.env, "ADP_TOOLS_PREPARED_BINDINGS": str(path), "ADP_TOOLS_ENVIRONMENT": c["environment"],
               "ADP_TOOLS_AWS_REGION": c["region"], "ADP_TOOLS_ACCOUNT_ID": c["account"],
               "ADP_TOOLS_EKS_CLUSTER_NAME": c["core"]["cluster"], "ADP_TOOLS_STATE_BUCKET": c["backends"]["bootstrap"]["bucket"],
               "ADP_SOURCE_REVISION": c["source_revision"]}
        self.run(["bash", "modules/tools/facade/deploy.sh"], env=env)
        before = json.loads(self.run(["kubectl", "get", "configmap", "bedrockgateway-config", "-n", "adp-gateway", "-o", "json"]))
        write(self.attempt / "gateway-config.before.private.json", before)
        patch, expected = gateway_patch(before, binding)
        if len(patch) > 2:
            patch_path = self.attempt / "gateway-config.patch.json"
            write(patch_path, patch)
            self.run(["kubectl", "patch", "configmap", "bedrockgateway-config", "-n", "adp-gateway", "--type=json", "--patch-file", str(patch_path)])
        after = json.loads(self.run(["kubectl", "get", "configmap", "bedrockgateway-config", "-n", "adp-gateway", "-o", "json"]))
        require(after["metadata"]["uid"] == before["metadata"]["uid"] and after["data"] == expected,
                "unrelated gateway configuration changed")
        write(self.attempt / "gateway-config.after.private.json", after)
        # Deterministic annotation recovers a lost restart response without a
        # second rolling update. Recheck UID/resourceVersion on the existing core.
        deployment = json.loads(self.run(["kubectl", "get", "deployment", "bedrockgateway", "-n", "adp-gateway", "-o", "json"]))
        annotations = deployment["spec"]["template"]["metadata"].get("annotations", {})
        token = digest(encoded({key: expected[key] for key in ("ADP_TOOLS_GATEWAY_ROLE_ARN", "ADP_TOOLS_FACADE_ROLE_ARN",
                                                              "ADP_TOOLS_ASSERTION_KEY_ARN", "ADP_TOOLS_RECONCILER_ROLE_ARN")}))
        if annotations.get("adp.io/tools-prepared") != token:
            patch = [{"op": "test", "path": "/metadata/uid", "value": deployment["metadata"]["uid"]},
                     {"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]},
                     {"op": "add", "path": "/spec/template/metadata/annotations", "value": {**annotations, "adp.io/tools-prepared": token}}]
            path = self.attempt / "gateway-rollout.patch.json"
            write(path, patch)
            self.run(["kubectl", "patch", "deployment", "bedrockgateway", "-n", "adp-gateway", "--type=json", "--patch-file", str(path)])
        self.run(["kubectl", "rollout", "status", "deployment/bedrockgateway", "-n", "adp-gateway", "--timeout=300s"])
        return binding

    def verify_targets(self):
        expected = {"websearch", "browser", "code-interpreter"}
        for _ in range(90):
            targets = self.aws("bedrock-agentcore-control", "list-gateway-targets", "--gateway-identifier", self.gateway["gateway_id"]).get("items", [])
            require({item["name"] for item in targets} == expected and len(targets) == 3, "unexpected gateway targets")
            if all(item.get("status") == "READY" for item in targets):
                write(self.attempt / "targets.private.json", targets)
                return
            require(all(item.get("status") in {"READY", "CREATING", "UPDATING"} for item in targets), "target setup failed; preserve original state")
            time.sleep(10)
        raise Refused("original targets still pending; resume operation")

    def execute(self, *, apply, stage=None):
        self.source()
        self.target()
        self.load_states()
        if not apply:
            require(stage in ROOTS, "select the next executable plan stage")
            if stage == "foundation":
                variables = self.foundation_vars()
            elif stage == "shared":
                variables = self.shared_vars(self.images(build=False))
            else:
                self.interceptor(deploy=False)
                variables = self.platform_vars()
            return self.stage(stage, variables, apply=False)
        self.stage("foundation", self.foundation_vars(), apply=True)
        images = self.images(build=True)
        self.interceptor(deploy=True)
        self.stage("shared", self.shared_vars(images), apply=True)
        # Actual role/function readback occurs inside the canonical bootstrap
        # data sources before signing-key policies can name these principals.
        self.stage("foundation", self.foundation_vars(), apply=True)
        self.stage("gateway", self.platform_vars(), apply=True)
        self.read_gateway()
        self.stage("targets", self.platform_vars(), apply=True)
        self.verify_targets()
        self.stage("foundation", self.foundation_vars(), apply=True)
        binding = self.runtime(images)
        self.stage("shared", self.shared_vars(images, admission=True), apply=True)
        # Infrastructure readiness only. No native input, provider invocation,
        # release SSM write, qualified receipt, or tenant grant occurs here.
        self.run(["aws", "lambda", "wait", "function-active-v2", "--function-name", f"adp-{self.config['environment']}-shared-tools-shared"])
        self.run(["kubectl", "rollout", "status", f"deployment/adp-{self.config['environment']}-shared-tools-browser",
                  "-n", self.config["core"]["browser_namespace"], "--timeout=300s"])
        result = {"status": "prepared", "qualification_status": "not_run", "runtime_verified": False,
                  "native_tests_run": False, "tenant_access_changed": False, "bindings": binding,
                  "attempt_directory": str(self.attempt), "admission_selection": self.config["runtime"],
                  "original_states": {name: {key: (state or {}).get(key) for key in ("lineage", "serial")} for name, state in self.states.items()}}
        write(self.work / "prepared.private.json", result)
        return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("validate", "plan", "install"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--stage", choices=tuple(ROOTS))
    parser.add_argument("--recover-failed-browser", type=Path,
                        help="reviewed first-create journal and live identity; state-only recovery followed by a new no-delete plan")
    args = parser.parse_args()
    try:
        config = configuration(read(args.config))
        require(args.recover_failed_browser is None or args.action == "install"
                or args.action == "plan" and args.stage == "shared", "Browser recovery needs install or shared-stage plan")
        if args.action == "validate":
            print(json.dumps({"status": "configuration_valid", "qualification_status": "not_run"}))
            return 0
        require(args.work_dir is not None, "private operation directory required")
        require(args.action != "install" or args.stage is None, "install runs the complete dependency sequence")
        installer = Installer(config, args.work_dir, recovery=args.recover_failed_browser)
        result = installer.execute(apply=args.action == "install", stage=args.stage)
        print(json.dumps({"status": result["status"], "qualification_status": "not_run", "work_directory": str(installer.work)}))
        return 0
    except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Tools installation stopped: {error if isinstance(error, Refused) else type(error).__name__}; inspect private operation evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
