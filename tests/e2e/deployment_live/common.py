"""Private target configuration, owner authentication and write-ahead recovery.

No provider/model operation is retried here. Reads may be polled by a scenario.
The versioned S3 journal is committed before a mutation, including GitLab notes.
It is intentionally separate from credentials and from ordinary Actions logs.
"""
from __future__ import annotations

import hashlib
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "modules/gateway/cli"
SUITES = ("devbox", "tools", "gitlab")
REQUIRED_PROVENANCE = {
    "devbox": {"gateway": "kubernetes", "devbox-image": "ami"},
    "tools": {"gateway": "kubernetes", "tools-facade": "kubernetes",
              "tools-shared": "lambda", "tools-browser": "kubernetes"},
    "gitlab": {"gateway": "kubernetes", "agent-worker": "ecr"},
}


class Refused(RuntimeError):
    """Only fixed check names, never provider bodies or credentials."""


def require(condition, name):
    if not condition:
        raise Refused(name)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def save(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as output:
        os.chmod(temporary, 0o600)
        output.write(canonical(value))
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def module(name):
    sys.path.insert(0, str(CLI))
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), CLI / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def https(value):
    parsed = urlsplit(value)
    require(parsed.scheme == "https" and parsed.hostname and not parsed.username
            and not parsed.password and not parsed.query and not parsed.fragment,
            "invalid_https_target")
    return value.rstrip("/")


def config(value):
    require(isinstance(value, dict) and value.get("schema_version") == 1, "invalid_configuration")
    for name in ("account_id", "region", "gateway_url", "owner", "journal_bucket", "provenance", *SUITES):
        require(name in value, "missing_configuration_field")
    require(re.fullmatch(r"[0-9]{12}", value["account_id"]), "invalid_account")
    require(re.fullmatch(r"[a-z0-9-]+", value["region"]), "invalid_region")
    https(value["gateway_url"])
    require(value["owner"].get("dedicated_test_identity") is True, "dedicated_test_identity_required")
    require(set(value["owner"]) == {"dedicated_test_identity", "secret_arn", "subject", "org_id", "user_id",
                                    "cognito_client_id", "cognito_pool_id"}, "invalid_owner_configuration")
    for name in SUITES:
        require(isinstance(value[name], dict), "invalid_suite_configuration")
        timeout = value[name].get("timeout_seconds")
        require(type(timeout) is int and 30 <= timeout <= 5400, "invalid_suite_timeout")
    # Timeouts bound observation; the existing platform caps bound actual spend.
    require(0 < float(value["gitlab"]["max_spend_usd"]) <= 25, "invalid_flow_budget")
    require(1 <= value["gitlab"]["max_attempts_per_node"] <= 3, "invalid_flow_attempt_limit")
    require(value["devbox"]["max_lease_minutes"] <= 60, "invalid_devbox_lease_limit")
    require(value["gitlab"].get("dedicated_test_project") is True, "dedicated_gitlab_project_required")
    require(value["devbox"].get("dedicated_test_box") is True, "dedicated_devbox_required")
    require(isinstance(value["tools"].get("team_id"), str) and value["tools"]["team_id"], "tool_team_identity_required")
    return value


def command(argv, *, data=None, timeout=120, env=None):
    result = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, env=env)
    require(result.returncode == 0, "subprocess_failed")
    return result.stdout


def validate_dependencies(target, suite):
    """Refuse locally before AWS, owner login, journals or runtime operations.

    Optional tools follow the selected suite and configured provenance probes;
    a Tools-only run does not require the Dev Box SSH stack or GitLab CLI.
    """
    require(suite in SUITES, "invalid_suite")
    executables = {"bash", "jq", "git", "aws"}
    if any(component.get("kind") == "kubernetes" for component in target["provenance"]):
        executables.add("kubectl")
    if suite == "devbox":
        executables.update({"openssl", "ssh", "ssh-keygen", "session-manager-plugin"})
    if suite == "gitlab":
        executables.add("glab")
    for name in sorted(executables):
        require(shutil.which(name), "runner_dependency_missing_" + name.replace("-", "_"))
    if suite == "gitlab":
        minimum = module("adp_gitlab_auth").MIN_GLAB
        environment = {**os.environ, "GLAB_CHECK_UPDATE": "false", "GLAB_PROMPT_DISABLED": "true"}
        version = command(["glab", "version"], env=environment, timeout=10).decode(errors="replace")
        match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", version)
        require(match and tuple(map(int, match.groups())) >= minimum, "runner_glab_version_unsupported")


def poll(read, *, seconds, interval=10):
    deadline = time.monotonic() + seconds
    while True:
        result = read()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise Refused("observation_timeout_original_operation_retained")
        time.sleep(min(interval, max(0, deadline - time.monotonic())))


class Journal:
    def __init__(self, s3, bucket, prefix, directory, *, binding, restore=False):
        self.s3, self.bucket, self.prefix = s3, bucket, prefix
        self.path = Path(directory) / "journal.json"
        self.etag = None
        if restore:
            response = s3.get_object(Bucket=bucket, Key=prefix + "/journal.json")
            self.etag = response["ETag"]
            self.value = json.loads(response["Body"].read())
            require(self.value["binding"] == binding, "journal_target_or_source_changed")
        else:
            self.value = {"schema_version": 1, "binding": binding, "operations": {}, "suites": {}}
        self.flush()

    def flush(self):
        save(self.path, self.value)
        options = {"IfMatch": self.etag} if self.etag else {"IfNoneMatch": "*"}
        result = self.s3.put_object(Bucket=self.bucket, Key=self.prefix + "/journal.json",
                                    Body=canonical(self.value), ContentType="application/json",
                                    ServerSideEncryption="AES256", **options)
        require(result.get("VersionId") not in (None, "null"), "journal_bucket_versioning_required")
        self.etag = result["ETag"]

    def once(self, name, request, action, *, project=lambda value: value, reconcile=None):
        existing = self.value["operations"].get(name)
        if existing:
            require(existing["request_hash"] == digest(request), "operation_binding_changed")
            if existing["status"] != "confirmed":
                require(reconcile is not None, "uncertain_operation_requires_readback")
                result = reconcile(existing)
                require(result is not None, "uncertain_operation_requires_readback")
                existing.update(status="confirmed", result=project(result), finished_at=time.time(), reconciled=True)
                self.flush()
            return existing.get("result")
        entry = {"status": "attempted", "request_hash": digest(request), "started_at": time.time()}
        self.value["operations"][name] = entry
        self.flush()  # Required before the first possible side effect.
        result = action()
        entry.update(status="confirmed", result=project(result), finished_at=time.time())
        self.flush()
        return entry["result"]

    def record(self, name, value):
        self.value[name] = value
        self.flush()


class Context:
    def __init__(self, target, directory, qualification, release, *, mode, suite):
        import boto3
        from botocore.config import Config

        self.target, self.directory = config(target), Path(directory)
        validate_dependencies(self.target, suite)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.qualification, self.mode, self.suite = qualification, mode, suite
        require(re.fullmatch(r"live-[0-9]+", qualification), "invalid_qualification_id")
        self.aws = boto3.Session(region_name=target["region"])
        # No SDK replay of mutations (including note-equivalent Lambda/tool operations).
        self.aws_config = Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 1})
        identity = self.client("sts").get_caller_identity()
        require(identity["Account"] == target["account_id"], "aws_account_mismatch")
        require(re.fullmatch(r"[0-9a-f]{40}", release), "target_release_sha_required")
        source = command(["git", "rev-parse", "HEAD"]).decode().strip()
        self.binding = {"qualification": qualification, "target_release_sha": release,
                        "test_source_sha": source, "configuration_sha256": digest(target),
                        "account_id": identity["Account"], "owner_subject": target["owner"]["subject"],
                        "suite": suite}
        self.journal = Journal(self.client("s3"), target["journal_bucket"],
                               "deployment-live/" + qualification + "/" + suite,
                               self.directory, binding=self.binding, restore=mode in {"observe", "continue", "cleanup"})
        attempts = self.journal.value.setdefault("workflow_attempts", [])
        attempts.append({"mode": mode, "run_id": os.environ.get("GITHUB_RUN_ID"),
                         "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
                         "actor": os.environ.get("GITHUB_ACTOR"), "at": time.time()})
        self.journal.flush()
        self.authenticate()

    def client(self, service):
        return self.aws.client(service, config=self.aws_config)

    def authenticate(self):
        owner = self.target["owner"]
        secret = self.client("secretsmanager").get_secret_value(SecretId=owner["secret_arn"])
        credentials = json.loads(secret["SecretString"])
        # A new dedicated-user session, never an operator's rotating refresh token.
        response = self.client("cognito-idp").initiate_auth(
            ClientId=owner["cognito_client_id"], AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": credentials["username"], "PASSWORD": credentials["password"]})
        require("AuthenticationResult" in response, "dedicated_login_requires_interactive_challenge")
        auth = response["AuthenticationResult"]
        for key in list(os.environ):
            if key.startswith(("ADP_", "BG_")):
                os.environ.pop(key)
        # Named deployment support isolates CLI tokens/config; HOME is never changed.
        auth_root = self.directory.parent / (self.suite + "-auth")
        os.environ.update(ADP_HOME=str(auth_root), BG_CONFIG_DIR=str(auth_root / "empty"),
                          ADP_TENANT_ID=owner["org_id"])
        deployments = module("adp_deployments")
        if self.journal.value.get("cli_registry"):
            save(auth_root / "deployments.json", self.journal.value["cli_registry"])
        deployments.add("live-test", self.target["gateway_url"])
        selected = deployments.resolve("live-test")
        os.environ.update(selected.environment())
        self.journal.record("cli_registry", json.loads((auth_root / "deployments.json").read_text()))
        save(selected.config_dir / "config.json", {
            "gateway_url": self.target["gateway_url"], "user_pool_id": owner["cognito_pool_id"],
            "client_id": owner["cognito_client_id"], "region": self.target["region"]})
        save(selected.config_dir / "tokens.json", {
            "access_token": auth["AccessToken"], "id_token": auth["IdToken"],
            "refresh_token": auth["RefreshToken"], "expires_at": int(time.time()) + auth["ExpiresIn"]})
        self.auth_root, self.selected = auth_root, selected
        self.common = module("adp_common")
        self.api = self.common.Api()
        actual = self.api.request("GET", "/auth/me")
        part = auth["AccessToken"].split(".")[1]
        subject = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["sub"]
        require(subject == owner["subject"] and actual.get("user_id") == subject
                and actual.get("org_id") == owner["org_id"], "adp_owner_mismatch")
        # Gate decisions use TokenContext.user_id (SSO subject); Tools stores use
        # the separately configured internal canonical User.id.
        self.actor_id = actual["user_id"]
        self.journal.record("adp.actor_id", self.actor_id)

    def mutate(self, name, path, body=None, *, method="POST", headers=None, project=lambda v: v, reconcile=None):
        return self.journal.once(name, {"method": method, "path": path, "body": body},
            lambda: self.api.request(method, path, body, extra_headers=headers), project=project, reconcile=reconcile)

    def kube(self, cluster, namespace, kind, name):
        kubeconfig = self.directory.parent / (self.suite + "-" + cluster + "-kubeconfig")
        if not kubeconfig.exists():
            command(["aws", "eks", "update-kubeconfig", "--name", cluster,
                     "--region", self.target["region"], "--kubeconfig", str(kubeconfig)])
        return json.loads(command(["kubectl", "--kubeconfig", str(kubeconfig), "--request-timeout=20s",
                                  "-n", namespace, "get", kind, name, "-o", "json"]))

    def provenance(self):
        required = REQUIRED_PROVENANCE[self.suite]
        components = self.target["provenance"]
        for name, kind in required.items():
            require(len([c for c in components if c.get("module") == name and c.get("kind") == kind]) == 1,
                    "required_suite_provenance_missing_" + name.replace("-", "_"))
        observed = []
        for component in components:
            if component["module"] not in required:
                continue
            # Read actual immutable AMI/digests, independently of the reviewed compatibility receipt.
            kind = component["kind"]
            if kind == "ami":
                row = self.client("ec2").describe_images(ImageIds=[component["id"]])["Images"][0]
                actual = row["ImageId"]
                require(row["State"] == "available", "qualified_ami_unavailable")
            elif kind == "lambda":
                row = self.client("lambda").get_function(FunctionName=component["id"])
                require(row["Configuration"].get("State") == "Active"
                        and row["Configuration"].get("LastUpdateStatus") == "Successful", "lambda_not_ready")
                actual = row["Code"].get("ResolvedImageUri", row["Configuration"].get("CodeSha256"))
            elif kind == "kubernetes":
                row = self.kube(component["cluster"], component["namespace"], "deployment", component["id"])
                container = next(c for c in row["spec"]["template"]["spec"]["containers"] if c["name"] == component["container"])
                actual = container["image"]
                require("@sha256:" in actual, "deployment_image_must_be_digest_pinned")
                replicas = row["spec"].get("replicas", 1)
                require(replicas > 0 and row["status"].get("observedGeneration") == row["metadata"]["generation"]
                        and all(row["status"].get(k) == replicas for k in ("availableReplicas", "updatedReplicas", "readyReplicas"))
                        and row["status"].get("unavailableReplicas", 0) == 0, "deployment_rollout_incomplete")
            elif kind == "ecr":
                fingerprint = component["artifact"].rsplit("@", 1)[-1]
                require(re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint), "worker_image_digest_required")
                row = self.client("ecr").describe_images(repositoryName=component["id"],
                    imageIds=[{"imageDigest": fingerprint}])["imageDetails"]
                require(len(row) == 1 and row[0]["imageDigest"] == fingerprint, "worker_image_unavailable")
                actual = (self.target["account_id"] + ".dkr.ecr." + self.target["region"] + ".amazonaws.com/"
                          + component["id"] + "@" + fingerprint)
            else:
                raise Refused("unsupported_provenance_probe")
            require(actual == component["artifact"], "deployed_artifact_changed")
            proof = component["compatibility_receipt"]
            response = self.client("s3").get_object(Bucket=proof["bucket"], Key=proof["key"], VersionId=proof["version_id"])
            raw = response["Body"].read()
            require(hashlib.sha256(raw).hexdigest() == proof["sha256"], "compatibility_receipt_changed")
            receipt = json.loads(raw)
            require(receipt["target_release_sha"] == self.binding["target_release_sha"]
                    and receipt["artifact"] == actual and receipt["module"] == component["module"]
                    and receipt["source_sha"] == component["source_sha"]
                    and receipt["inputs_sha256"] == component["inputs_sha256"]
                    and receipt["compatible"] is True, "module_compatibility_unverified")
            observed.append({"module": component["module"], "artifact": actual,
                             "source_sha": component["source_sha"], "proof_sha256": proof["sha256"]})
        require(bool(observed), "empty_deployment_provenance")
        self.journal.record("provenance", observed)

    def retained_health(self):
        checks = self.target.get("retained_health", [])
        require(checks, "retained_health_checks_required")
        passed = []
        for item in checks:
            value = self.api.request("GET", item["path"])
            for pointer, expected in item["equals"].items():
                actual = value
                for key in pointer.strip("/").split("/"):
                    actual = actual[int(key)] if isinstance(actual, list) else actual[key]
                require(actual == expected, "retained_health_changed")
            passed.append({"path": item["path"], "assertions": len(item["equals"])})
        self.journal.record("retained_health", passed)
