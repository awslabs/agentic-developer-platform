"""Offline tests for the human/CI Insights deployment entrypoint."""

import base64
import fnmatch
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest


SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "deploy.sh"
IMAGE = "registry.example/insights@sha256:" + "a" * 64
DISTILLER_IMAGE = "registry.example/distiller@sha256:" + "b" * 64
KMS_KEY_ARN = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000001"
WORKER_IMAGE = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:" + "d" * 64
PUBLIC_PEM = "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(
    bytes.fromhex("302a300506032b6570032100") + b"x" * 32).decode() + "\n-----END PUBLIC KEY-----\n"
AUTHORITY = "http://bedrockgateway.adp-gateway.svc.cluster.local:80"
STUB = r'''
import json
import os
import pathlib
import shlex
import sys

command = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if command == "aws" and args[:2] == ["ssm", "get-parameter"] and "/insights/" in args[args.index("--name") + 1]:
    name = args[args.index("--name") + 1]
    with pathlib.Path(os.environ["TEST_RECEIVER_READS"]).open("a") as log:
        log.write(name + "\n")
    if os.environ.get("TEST_RECEIVER_DENIED"):
        sys.exit(45)
    value = os.environ["TEST_RECEIVER_KEYS"] if name.endswith("verification-keys") else os.environ["TEST_RECEIVER_URL"]
    print(os.environ.get("TEST_RECEIVER_RESPONSE", json.dumps({"Parameter": {
        "Name": name, "Type": "String", "Version": 1, "Value": value,
        "ARN": "arn:aws:ssm:us-east-1:000000000000:parameter" + name
    }})))
    sys.exit(0)
if command == "aws" and args[0] in ("ssm", "sts"):
    print("000000000000" if args[0] == "ssm" else os.environ.get("TEST_ACTIVE_ACCOUNT", "000000000000"))
    sys.exit(0)
with pathlib.Path(os.environ["TEST_CALLS"]).open("a") as log:
    log.write(shlex.join([command, *args]) + "\n")
if command == "terraform":
    backend = pathlib.Path(os.environ["TEST_BACKEND"])
    action = args[1]
    if action == "init":
        if os.environ.get("TEST_INIT_FAIL"):
            sys.exit(41)
        backend.write_text(next(value.removeprefix("-backend-config=key=") for value in args if value.startswith("-backend-config=key=")))
    elif action == "plan":
        for arg in args:
            if arg.startswith("-var-file="):
                source = pathlib.Path(arg.removeprefix("-var-file="))
                assert source.stat().st_mode & 0o077 == 0
                pathlib.Path(os.environ["TEST_VARIABLES"]).write_text(source.read_text())
        saved_plan = next((arg.removeprefix("-out=") for arg in args if arg.startswith("-out=")), None)
        if saved_plan:
            variables = dict(arg.removeprefix("-var=").split("=", 1) for arg in args if arg.startswith("-var="))
            pathlib.Path(saved_plan).write_text(json.dumps(variables))
    elif action == "apply":
        pathlib.Path(os.environ["TEST_STATE"]).write_text(pathlib.Path(args[-1]).read_text())
    elif action == "show":
        if os.environ.get("TEST_STATE_FAIL"):
            sys.exit(46)
        state = pathlib.Path(os.environ["TEST_STATE"])
        variables = json.loads(state.read_text()) if state.exists() else {}
        resources = []
        if variables.get("insights_source_refresh_enabled") == "true":
            env = [{"name": name, "value": variables.get(variable, default)} for name, variable, default in (
                ("INSIGHTS_SOURCE_REFRESH_ENABLED", "insights_source_refresh_enabled", "false"),
                ("INSIGHTS_NATIVE_REFRESH_ENABLED", "insights_native_refresh_enabled", "false"),
                ("INSIGHTS_CELL_ID", "insights_cell_id", ""),
                ("INSIGHTS_SERVICE_GATEWAY_URL", "insights_service_gateway_url", ""),
                ("INSIGHTS_EXPORT_GATEWAY_URL", "insights_export_gateway_url", ""),
            )]
            resources.append({"address": os.environ.get("TEST_PRIMARY_ADDRESS", "kubernetes_cron_job_v1.continuous[0]"), "values": {
                "spec": [{"job_template": [{"spec": [{"template": [{"spec": [{"container": [
                    {"name": "controller", "env": env}
                ]}]}]}]}]}]
            }})
            for cell in json.loads(variables.get("insights_additional_cell_ids", "[]")):
                extra = json.loads(json.dumps(resources[0]))
                extra["address"] = "kubernetes_cron_job_v1.continuous[" + json.dumps(cell) + "]"
                for item in extra["values"]["spec"][0]["job_template"][0]["spec"][0]["template"][0]["spec"][0]["container"][0]["env"]:
                    if item["name"] == "INSIGHTS_CELL_ID": item["value"] = cell
                resources.append(extra)
        print(os.environ.get("TEST_STATE_JSON", json.dumps({"format_version": "1.0", "values": {
            "root_module": {"resources": resources}
        }})))
    elif action == "output":
        if not backend.exists():
            sys.exit("Backend initialization required")
        if os.environ.get("TEST_OUTPUT_FAIL"):
            print("State read failed", file=sys.stderr)
            sys.exit(42)
        outputs = {name: {"value": os.environ[variable]} for name, variable in (
            ("emitter_image", "TEST_EXISTING_IMAGE"), ("distiller_image", "TEST_EXISTING_DISTILLER_IMAGE"),
            ("worker_image", "TEST_EXISTING_WORKER_IMAGE")
        ) if variable in os.environ}
        if "-json" in args:
            print(os.environ.get("TEST_OUTPUT_JSON", json.dumps(outputs)))
        else:
            print(outputs[args[-1]]["value"] if args[-1] in outputs else "Warning: No outputs found")
elif command == "aws" and args[:2] == ["eks", "update-kubeconfig"]:
    if os.environ.get("TEST_KUBECONFIG_FAIL"):
        sys.exit(43)
    pathlib.Path(args[args.index("--kubeconfig") + 1]).write_text(json.dumps({
        "cluster": args[args.index("--name") + 1], "context": args[args.index("--alias") + 1]
    }))
elif command == "kubectl":
    config = json.loads(pathlib.Path(args[args.index("--kubeconfig") + 1]).read_text())
    assert args[args.index("--context") + 1] == config["context"]
    if os.environ.get("TEST_KUBECTL_FAIL"):
        sys.exit(44)
'''


class DeployScriptTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        bin_dir = pathlib.Path(self.directory.name)
        self.log = bin_dir / "calls"
        self.backend = bin_dir / "backend"
        for command in ("aws", "terraform", "kubectl"):
            executable = bin_dir / command
            executable.write_text(f"#!{sys.executable}\n" + STUB)
            executable.chmod(0o755)
        self.env = os.environ | {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "TEST_CALLS": str(self.log),
            "TEST_BACKEND": str(self.backend),
            "TEST_RECEIVER_READS": str(bin_dir / "receiver-reads"),
            "TEST_VARIABLES": str(bin_dir / "variables"),
            "TEST_STATE": str(bin_dir / "state"),
            "TEST_RECEIVER_KEYS": json.dumps({"test-key": PUBLIC_PEM}),
            "TEST_RECEIVER_URL": AUTHORITY,
        }

    def invoke(self, *args, env=None):
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env or self.env)

    def test_unrelated_stages_preserve_rollout_owned_distiller(self):
        workloads = (SCRIPT.parent / "platform/workloads.tf").read_text()
        deployment = workloads.split('resource "kubernetes_deployment_v1" "service" {', 1)[1].split('\nresource ', 1)[0]
        self.assertRegex(deployment, r'ignore_changes\s*=\s*\[\s*spec\[0\]\.replicas\s*[,\]]')
        for stage in (("--infra",), ("--emitter", "--image", IMAGE), ("--worker", "--image", WORKER_IMAGE)):
            with self.subTest(stage=stage):
                result = self.invoke(*stage, "--env", "dev", "--region", "us-east-1", env=self.env | {
                    "TEST_EXISTING_DISTILLER_IMAGE": DISTILLER_IMAGE,
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.log.read_text()
                self.assertIn(f"-var=distiller_image={DISTILLER_IMAGE}", calls)
                self.assertNotIn("kubectl", calls)
                self.log.unlink()

    def test_plan_shows_changes_without_applying(self):
        result = self.invoke("--infra", "--plan", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text()
        self.assertIn(" init ", calls)
        self.assertIn(" validate", calls)
        self.assertIn(" plan ", calls)
        self.assertNotIn(" apply ", calls)
        self.assertIn("adp-terraform-state-000000000000", calls)
        plan = next(shlex.split(call) for call in calls.splitlines() if " plan " in call)
        self.assertIn("-var=emitter_image=", plan)
        self.assertIn("-var=distiller_image=", plan)
        self.assertIn("-var=worker_image=", plan)
        self.assertFalse(pathlib.Path(self.env["TEST_RECEIVER_READS"]).exists())
        self.assertIn("output -json", calls)
        self.assertNotIn("output -raw", calls)

    def test_apply_uses_saved_plan(self):
        result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" apply -input=false ", self.log.read_text())

    def test_continuous_stage_reuses_reviewed_images_and_requires_explicit_admission(self):
        settings = self.env | {
            "TEST_EXISTING_IMAGE": IMAGE, "TEST_EXISTING_WORKER_IMAGE": WORKER_IMAGE,
            "ADP_CONTINUOUS_EMITTER_IMAGE": IMAGE, "ADP_CONTINUOUS_WORKER_IMAGE": WORKER_IMAGE,
            "TF_VAR_insights_cell_id": "cell-a", "TF_VAR_enable_worker_repository": "true",
            "TF_VAR_insights_service_gateway_url": "https://service.example/dev",
            "TF_VAR_insights_export_gateway_url": "https://service.example/dev/agent",
        }
        args = ("--continuous", "--env", "dev", "--region", "us-east-1")
        for missing in ("ADP_CONTINUOUS_EMITTER_IMAGE", "ADP_CONTINUOUS_WORKER_IMAGE",
                        "TF_VAR_insights_cell_id", "TF_VAR_enable_worker_repository"):
            with self.subTest(missing=missing):
                result = self.invoke(*args, env=settings | {missing: ""})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.log.exists() and " apply " in self.log.read_text())
                self.log.unlink(missing_ok=True)
        result = self.invoke(*args, env=settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text()
        for binding in ("-var=insights_source_refresh_enabled=true", "-var=insights_native_refresh_enabled=true",
                        "-var=insights_cell_id=cell-a", "-var=worker_image=" + WORKER_IMAGE):
            self.assertIn(binding, calls)
        self.assertIn(" apply -input=false ", calls)

    def test_enabled_collection_survives_worker_recovery_and_ordinary_releases(self):
        settings = self.env | {
            "TEST_EXISTING_IMAGE": IMAGE, "TEST_EXISTING_WORKER_IMAGE": WORKER_IMAGE,
            "TEST_EXISTING_DISTILLER_IMAGE": DISTILLER_IMAGE,
            "ADP_CONTINUOUS_EMITTER_IMAGE": IMAGE, "ADP_CONTINUOUS_WORKER_IMAGE": WORKER_IMAGE,
            "TF_VAR_insights_cell_id": "cell-a", "TF_VAR_enable_worker_repository": "true",
            "TF_VAR_insights_service_gateway_url": "https://service.example/dev",
            "TF_VAR_insights_export_gateway_url": "https://service.example/dev/agent",
        }
        result = self.invoke("--continuous", "--env", "dev", "--region", "us-east-1", env=settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        ordinary = settings | {"TF_VAR_insights_cell_id": "", "TF_VAR_insights_source_refresh_enabled": "false",
                               "TF_VAR_insights_native_refresh_enabled": "false",
                               "TF_VAR_insights_service_gateway_url": "", "TF_VAR_insights_export_gateway_url": ""}
        recovery_image = WORKER_IMAGE.rsplit(":", 1)[0] + ":" + "e" * 64
        for stage in (("--worker", "--image", recovery_image), ("--infra",),
                      ("--emitter", "--image", IMAGE), ("--distiller", "--image", DISTILLER_IMAGE)):
            with self.subTest(stage=stage):
                self.log.unlink()
                result = self.invoke(*stage, "--env", "dev", "--region", "us-east-1", env=ordinary)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = next(shlex.split(call) for call in self.log.read_text().splitlines() if " plan " in call)
                self.assertIn("-var=insights_source_refresh_enabled=true", plan)
                self.assertIn("-var=insights_native_refresh_enabled=true", plan)
                self.assertIn("-var=insights_cell_id=cell-a", plan)
                self.assertIn("-var=insights_service_gateway_url=https://service.example/dev", plan)
                self.assertIn("-var=insights_export_gateway_url=https://service.example/dev/agent", plan)
                self.assertIn("-var=emitter_image=" + IMAGE, plan)
                self.assertIn("-var=distiller_image=" + DISTILLER_IMAGE, plan)
                if stage[0] == "--worker":
                    self.assertIn("-var=worker_image=" + recovery_image, plan)
                    ordinary["TEST_EXISTING_WORKER_IMAGE"] = recovery_image

    def test_explicit_project_schedule_maintenance_requires_enabled_collection(self):
        args = ("--infra", "--additional-cells", '["cell-b"]', "--env", "dev", "--region", "us-east-1")
        result = self.invoke(*args)
        self.assertNotEqual(result.returncode, 0)
        state = pathlib.Path(self.env["TEST_STATE"])
        state.write_text(json.dumps({"insights_source_refresh_enabled": "true", "insights_native_refresh_enabled": "false",
            "insights_cell_id": "cell-a", "insights_service_gateway_url": "https://service.example/dev"}))
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(state.read_text())["insights_additional_cell_ids"], '["cell-b"]')

    def test_additional_project_schedules_survive_ordinary_releases(self):
        state = pathlib.Path(self.env["TEST_STATE"])
        for address in ('kubernetes_cron_job_v1.continuous[0]', 'kubernetes_cron_job_v1.continuous["primary"]'):
            with self.subTest(address=address):
                state.write_text(json.dumps({
                    "insights_source_refresh_enabled": "true", "insights_native_refresh_enabled": "false",
                    "insights_cell_id": "cell-a", "insights_additional_cell_ids": '["cell-b","cell-c"]',
                    "insights_service_gateway_url": "https://service.example/dev",
                }))
                result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1", env=self.env | {
                    "TEST_PRIMARY_ADDRESS": address, "TF_VAR_insights_additional_cell_ids": "[]"})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(state.read_text())["insights_additional_cell_ids"], '["cell-b","cell-c"]')

    def test_collection_is_default_off_and_requires_explicit_disable(self):
        result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1",
                             env=self.env | {"TEST_STATE_JSON": '{"format_version":"1.0"}'})
        self.assertEqual(result.returncode, 0, result.stderr)
        state = pathlib.Path(self.env["TEST_STATE"])
        self.assertEqual(json.loads(state.read_text())["insights_source_refresh_enabled"], "false")
        enabled = {"insights_source_refresh_enabled": "true", "insights_native_refresh_enabled": "true",
                   "insights_cell_id": "cell-a"}
        state.write_text(json.dumps(enabled))
        result = self.invoke("--disable-continuous", "--plan", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(state.read_text()), enabled)
        for stage in ("--disable-continuous", "--infra"):
            result = self.invoke(stage, "--env", "dev", "--region", "us-east-1")
            self.assertEqual(result.returncode, 0, result.stderr)
            saved = json.loads(state.read_text())
            self.assertEqual(saved["insights_source_refresh_enabled"], "false")
            self.assertEqual(saved["insights_native_refresh_enabled"], "false")

    def test_ordinary_release_retains_source_only_collection(self):
        pathlib.Path(self.env["TEST_STATE"]).write_text(json.dumps({
            "insights_source_refresh_enabled": "true", "insights_native_refresh_enabled": "false",
            "insights_cell_id": "cell-a",
            "insights_service_gateway_url": "https://service.example/dev",
        }))
        result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-var=insights_source_refresh_enabled=true", self.log.read_text())
        self.assertIn("-var=insights_native_refresh_enabled=false", self.log.read_text())

    def test_ordinary_release_refuses_unreadable_or_invalid_controller_state(self):
        for settings in ({"TEST_STATE_FAIL": "1"}, {"TEST_STATE_JSON": "not-json"},
                         {"TEST_STATE_JSON": '{"format_version":"1.0","values":null}'}):
            with self.subTest(settings=settings):
                self.log.unlink(missing_ok=True)
                result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1", env=self.env | settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(" plan ", self.log.read_text())

        for settings in ({"insights_native_refresh_enabled": "invalid"}, {"insights_cell_id": ""}):
            with self.subTest(settings=settings):
                self.log.unlink()
                pathlib.Path(self.env["TEST_STATE"]).write_text(json.dumps({
                    "insights_source_refresh_enabled": "true", "insights_native_refresh_enabled": "true",
                    "insights_cell_id": "cell-a",
                } | settings))
                result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(" plan ", self.log.read_text())

    def test_bootstrap_emits_policy_without_aws_calls(self):
        result = self.invoke("--bootstrap-ci", "--kms-key-arn", KMS_KEY_ARN, "--account", "000000000000", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        policy = json.loads(result.stdout)
        identity_read = next(statement for statement in policy["Statement"]
                             if "iam:GetRole" in statement["Action"])
        self.assertEqual(set(identity_read["Resource"]), {
            "arn:aws:iam::000000000000:role/adp-dev-insights-emitter",
            "arn:aws:iam::000000000000:role/adp-dev-insights-distiller",
            "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader",
        })
        self.assertTrue(all(action.startswith(("iam:Get", "iam:List"))
                            for action in identity_read["Action"]))
        self.assertIn("arn:aws:s3:::adp-terraform-state-000000000000/dev/platform/terraform.tfstate", str(policy))
        self.assertIn("ecr:DescribeImages", str(policy))
        self.assertIn("s3:GetEncryptionConfiguration", str(policy))
        self.assertNotIn("s3:GetBucketEncryption", str(policy))
        scoped = {statement.get("Sid"): statement for statement in policy["Statement"] if statement.get("Sid")}
        self.assertEqual(scoped["ContinuousSourceRead"]["Resource"],
                         "arn:aws:s3:::adp-dev-insights-evidence/continuous/v1/*")
        self.assertEqual(scoped["FrontendReleaseRead"]["Resource"],
                         "arn:aws:s3:::adp-dev-deployment-evidence-000000000000/deployment-evidence/v1/*/release/gateway-frontend.json")
        self.assertEqual(scoped["FrontendReleaseList"]["Condition"], {
            "StringLike": {"s3:prefix": "deployment-evidence/v1/*/release/gateway-frontend.json"}})
        self.assertEqual(scoped["ReviewedGatewayImageRead"]["Resource"],
                         "arn:aws:ecr:us-east-1:000000000000:repository/adp-gateway")
        ssm_read = next(statement for statement in policy["Statement"] if statement["Action"] == "ssm:GetParameter")
        self.assertEqual(set(ssm_read["Resource"]), {
            "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/platform/account-id",
            "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/insights/deployment-config",
            "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/insights/l5-consumer-verification-keys",
            "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/insights/l5-authority-gateway-url",
            "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/gateway/cloudfront-domain",
        })
        network_read = next(statement for statement in policy["Statement"]
                            if "ec2:DescribeVpcEndpoints" in statement["Action"])
        self.assertEqual(set(network_read["Action"]), {
            "ec2:DescribePrefixLists", "ec2:DescribeVpcEndpoints", "ec2:DescribeNetworkInterfaces",
        })
        self.assertEqual(network_read["Condition"], {"StringEquals": {"aws:RequestedRegion": "us-east-1"}})
        self.assertFalse(self.log.exists())

    def test_bootstrap_requires_an_exact_key_in_the_selected_account_and_region(self):
        for key in (None, KMS_KEY_ARN.replace("key/", "alias/"),
                    KMS_KEY_ARN.rsplit("/", 1)[0] + "/*",
                    KMS_KEY_ARN.replace("us-east-1", "us-west-2"),
                    KMS_KEY_ARN.replace(":000000000000:", ":111111111111:")):
            with self.subTest(key=key):
                options = () if key is None else ("--kms-key-arn", key)
                result = self.invoke("--bootstrap-ci", "--account", "000000000000",
                                     "--env", "dev", "--region", "us-east-1", *options)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(result.stdout)
                self.assertFalse(self.log.exists())

    def test_bootstrap_cannot_administer_unrelated_keys_or_change_key_policies(self):
        result = self.invoke("--bootstrap-ci", "--kms-key-arn", KMS_KEY_ARN,
                             "--account", "000000000000", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        statements = json.loads(result.stdout)["Statement"]
        alias = "arn:aws:kms:us-east-1:000000000000:alias/adp-dev-insights-evidence"
        expected_resources = {
            "kms:Decrypt": {KMS_KEY_ARN},
            "kms:DescribeKey": {KMS_KEY_ARN},
            "kms:GetKeyPolicy": {KMS_KEY_ARN},
            "kms:GetKeyRotationStatus": {KMS_KEY_ARN},
            "kms:ListResourceTags": {KMS_KEY_ARN},
            "kms:EnableKeyRotation": {KMS_KEY_ARN},
            "kms:CreateAlias": {alias, KMS_KEY_ARN},
            "kms:DeleteAlias": {alias},
        }
        actual_resources = {}
        for statement in statements:
            actions = statement["Action"]
            actions = [actions] if isinstance(actions, str) else actions
            resources = statement["Resource"]
            resources = [resources] if isinstance(resources, str) else resources
            for action in actions:
                if action == "kms:ListAliases":
                    self.assertEqual(resources, ["*"])
                    self.assertEqual(statement["Condition"], {
                        "StringEquals": {"aws:RequestedRegion": "us-east-1"}})
                elif action.startswith("kms:"):
                    actual_resources.setdefault(action, set()).update(resources)
        # This exact allowlist excludes CreateKey, PutKeyPolicy, tag changes,
        # alias repointing, key deletion and wildcard key authority.
        self.assertEqual(actual_resources, expected_resources)
        self.assertFalse(self.log.exists())

    def test_bootstrap_cannot_bypass_role_admission_or_boundaries(self):
        result = self.invoke("--bootstrap-ci", "--kms-key-arn", KMS_KEY_ARN, "--account", "000000000000", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        statements = json.loads(result.stdout)["Statement"]
        for role in ("emitter", "distiller", "unreviewed"):
            resource = f"arn:aws:iam::000000000000:role/adp-dev-insights-{role}"
            for action in ("iam:CreateRole", "iam:PutRolePolicy", "iam:UpdateAssumeRolePolicy",
                           "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
                           "iam:AttachRolePolicy", "iam:PassRole"):
                with self.subTest(role=role, action=action):
                    for statement in statements:
                        actions = statement["Action"]
                        resources = statement["Resource"]
                        actions = [actions] if isinstance(actions, str) else actions
                        resources = [resources] if isinstance(resources, str) else resources
                        self.assertFalse(statement["Effect"] == "Allow" and
                                         any(fnmatch.fnmatchcase(action, pattern) for pattern in actions) and
                                         any(fnmatch.fnmatchcase(resource, pattern) for pattern in resources))
        self.assertFalse(self.log.exists())

    def test_bootstrap_lock_access_is_limited_to_the_insights_backend(self):
        result = self.invoke("--bootstrap-ci", "--kms-key-arn", KMS_KEY_ARN, "--account", "000000000000", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        statements = json.loads(result.stdout)["Statement"]
        lock = next(s for s in statements if s.get("Sid") == "InsightsStateLock")
        self.assertEqual(set(lock["Action"]), {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"})
        self.assertEqual(lock["Resource"], "arn:aws:dynamodb:us-east-1:000000000000:table/adp-terraform-locks")
        self.assertEqual(lock["Condition"], {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": [
            "adp-terraform-state-000000000000/dev/modules/insights/terraform.tfstate",
            "adp-terraform-state-000000000000/dev/modules/insights/terraform.tfstate-md5",
        ]}})
        describe = next(s for s in statements if s.get("Sid") == "InsightsStateLockTable")
        self.assertEqual(describe["Action"], "dynamodb:DescribeTable")
        self.assertEqual(describe["Resource"], lock["Resource"])
        self.assertFalse(self.log.exists())

    def test_bootstrap_state_access_excludes_optional_roots_and_platform_writes(self):
        result = self.invoke("--bootstrap-ci", "--kms-key-arn", KMS_KEY_ARN, "--account", "000000000000", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        statements = json.loads(result.stdout)["Statement"]

        def permits(action, resource):
            return any(statement["Effect"] == "Allow" and
                       any(fnmatch.fnmatchcase(action, pattern) for pattern in
                           ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])) and
                       any(fnmatch.fnmatchcase(resource, pattern) for pattern in
                           ([statement["Resource"]] if isinstance(statement["Resource"], str) else statement["Resource"]))
                       for statement in statements)

        bucket = "arn:aws:s3:::adp-terraform-state-000000000000"
        ordinary = bucket + "/dev/modules/insights/terraform.tfstate"
        platform = bucket + "/dev/platform/terraform.tfstate"
        optional = bucket + "/dev/modules/insights/poc/devlake/terraform.tfstate"
        self.assertTrue(permits("s3:ListBucket", bucket))
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            with self.subTest(action=action):
                self.assertTrue(permits(action, ordinary))
                self.assertFalse(permits(action, optional))
                self.assertFalse(permits(action, ordinary + ".backup"))
                self.assertEqual(permits(action, platform), action == "s3:GetObject")
        self.assertFalse(self.log.exists())

    def test_ordinary_plans_and_upgrades_ignore_optional_flags_and_state(self):
        modes = ({}, {"FEATURE_DEVLAKE_CONNECTORS_ENABLED": "true", "DEVLAKE_COLLECTION_ENABLED": "false"},
                 {"FEATURE_DEVLAKE_CONNECTORS_ENABLED": "true", "DEVLAKE_COLLECTION_ENABLED": "true"})
        for flags in modes:
            for stage, options in (("infra", ("--plan",)), ("emitter", ("--image", IMAGE)),
                                   ("distiller", ("--image", DISTILLER_IMAGE))):
                with self.subTest(stage=stage, flags=flags):
                    self.log.write_text("")
                    result = self.invoke(f"--{stage}", *options, "--env", "dev", "--region", "us-east-1",
                                         env=self.env | flags)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.backend.read_text(), "dev/modules/insights/terraform.tfstate")
                    calls = [shlex.split(call) for call in self.log.read_text().splitlines()]
                    terraform_calls = [call for call in calls if call[0] == "terraform"]
                    self.assertTrue(terraform_calls)
                    self.assertTrue(all(call[1] == f"-chdir={SCRIPT.parent / 'platform'}" for call in terraform_calls))
                    self.assertFalse(any("devlake" in argument.lower() for call in calls for argument in call))
                    self.assertEqual(any("apply" in call for call in terraform_calls), stage != "infra")

    def test_infra_plan_preserves_existing_emitter_image(self):
        result = self.invoke("--infra", "--plan", "--env", "dev", "--region", "us-east-1",
                             env=self.env | {"TEST_EXISTING_IMAGE": IMAGE, "TEST_EXISTING_DISTILLER_IMAGE": DISTILLER_IMAGE})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-var=emitter_image=" + IMAGE, self.log.read_text())
        self.assertIn("-var=distiller_image=" + DISTILLER_IMAGE, self.log.read_text())

    def test_service_update_preserves_the_other_image(self):
        replacement_image = "registry.example/replacement@sha256:" + "c" * 64
        for stage, expected_emitter, expected_distiller in (
            ("emitter", replacement_image, DISTILLER_IMAGE), ("distiller", IMAGE, replacement_image)
        ):
            with self.subTest(stage=stage):
                result = self.invoke(f"--{stage}", "--image", replacement_image, "--plan", "--env", "dev", "--region", "us-east-1",
                                     env=self.env | {"TEST_EXISTING_IMAGE": IMAGE, "TEST_EXISTING_DISTILLER_IMAGE": DISTILLER_IMAGE})
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = shlex.split(next(call for call in reversed(self.log.read_text().splitlines()) if " plan " in call))
                self.assertIn("-var=emitter_image=" + expected_emitter, plan)
                self.assertIn("-var=distiller_image=" + expected_distiller, plan)

    def test_worker_update_preserves_installed_emitter_and_distiller(self):
        result = self.invoke("--worker", "--image", WORKER_IMAGE, "--plan", "--env", "dev", "--region", "us-east-1",
                             env=self.env | {"TEST_EXISTING_IMAGE": IMAGE, "TEST_EXISTING_DISTILLER_IMAGE": DISTILLER_IMAGE})
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self.log.read_text()
        for name, image in (("worker", WORKER_IMAGE), ("emitter", IMAGE), ("distiller", DISTILLER_IMAGE)):
            self.assertIn(f"-var={name}_image={image}", plan)
        self.assertEqual(self.backend.read_text(), "dev/modules/insights/terraform.tfstate")

    def test_worker_rejects_foreign_account_and_preserved_foreign_repository(self):
        foreign = "111111111111.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:" + "d" * 64
        result = self.invoke("--worker", "--image", foreign, "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())
        result = self.invoke("--infra", "--plan", "--env", "dev", "--region", "us-east-1",
                             env=self.env | {"TEST_EXISTING_WORKER_IMAGE": foreign})
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(" plan ", self.log.read_text())

    def test_selected_or_preserved_emitter_reads_exact_private_configuration(self):
        for stage, extra in (("emitter", ("--image", IMAGE)), ("infra", ()),
                             ("distiller", ("--image", DISTILLER_IMAGE))):
            with self.subTest(stage=stage):
                reads = pathlib.Path(self.env["TEST_RECEIVER_READS"])
                reads.unlink(missing_ok=True)
                result = self.invoke("--" + stage, "--plan", *extra, "--env", "dev", "--region", "us-east-1",
                                     env=self.env | {"TEST_EXISTING_IMAGE": IMAGE})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(reads.read_text().splitlines(), [
                    "/adp/dev/insights/l5-consumer-verification-keys", "/adp/dev/insights/l5-authority-gateway-url"])
                self.assertEqual(json.loads(pathlib.Path(self.env["TEST_VARIABLES"]).read_text()), {
                    "l5_consumer_verification_keys": {"test-key": PUBLIC_PEM}, "l5_authority_gateway_url": AUTHORITY})
                call = next(call for call in reversed(self.log.read_text().splitlines()) if " plan " in call)
                var_file = next(arg.split("=", 1)[1] for arg in shlex.split(call) if arg.startswith("-var-file="))
                self.assertFalse(pathlib.Path(var_file).exists())
                self.assertNotIn(PUBLIC_PEM, self.log.read_text())

    def test_unreadable_or_invalid_receiver_configuration_stops_before_plan(self):
        for change in ({"TEST_RECEIVER_DENIED": "1"}, {"TEST_RECEIVER_RESPONSE": "{}"},
                       {"TEST_RECEIVER_RESPONSE": "[]"}, {"TEST_RECEIVER_KEYS": "{}"},
                       {"TEST_RECEIVER_KEYS": json.dumps({"key": "-----BEGIN PRIVATE KEY-----"})},
                       {"TEST_RECEIVER_URL": AUTHORITY.replace(":80", ":8080")},
                       {"TEST_RECEIVER_URL": "https://gateway.example/path"}):
            with self.subTest(change=change):
                self.log.unlink(missing_ok=True)
                result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1",
                                     env=self.env | {"TEST_EXISTING_IMAGE": IMAGE} | change)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("No defaults were applied", result.stderr)
                self.assertNotIn(" plan ", self.log.read_text())
                self.assertNotIn(" apply ", self.log.read_text())

    def test_state_read_failure_stops_before_plan(self):
        result = self.invoke("--infra", "--env", "dev", "--region", "us-east-1", env=self.env | {"TEST_OUTPUT_FAIL": "1"})
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn("State read failed", result.stderr)
        self.assertNotIn(" plan ", self.log.read_text())
        self.assertNotIn(" apply ", self.log.read_text())

    def test_malformed_outputs_do_not_default_to_missing_images(self):
        for outputs in ("not-json", "[]", '{"emitter_image": {}}', '{"emitter_image": {"value": null}}',
                        '{"distiller_image": {"value": "Warning: No outputs found"}}'):
            with self.subTest(outputs=outputs):
                result = self.invoke("--infra", "--plan", "--env", "dev", "--region", "us-east-1",
                                     env=self.env | {"TEST_OUTPUT_JSON": outputs})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(" plan ", self.log.read_text())

    def test_verify_initializes_clean_backend_and_binds_cluster(self):
        self.assertFalse(self.backend.exists())
        result = self.invoke("--verify", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.backend.read_text(), "dev/modules/insights/terraform.tfstate")
        calls = [shlex.split(call) for call in self.log.read_text().splitlines()]
        self.assertEqual([call[2] for call in calls[:2]], ["init", "output"])
        self.assertIn("-reconfigure", calls[0])
        update, read = calls[-2:]
        self.assertEqual(update[:3], ["aws", "eks", "update-kubeconfig"])
        self.assertEqual(update[update.index("--name") + 1], "adp-dev-eks-cluster")
        self.assertEqual(update[update.index("--region") + 1], "us-east-1")
        kubeconfig = update[update.index("--kubeconfig") + 1]
        self.assertEqual(read[read.index("--kubeconfig") + 1], kubeconfig)
        self.assertEqual(read[read.index("--context") + 1], "arn:aws:eks:us-east-1:000000000000:cluster/adp-dev-eks-cluster")
        self.assertFalse(pathlib.Path(kubeconfig).exists())

    def test_verify_replaces_stale_target_without_changing_ambient_kubeconfig(self):
        self.backend.write_text("dev/modules/insights/terraform.tfstate")
        ambient = pathlib.Path(self.directory.name) / "ambient-kubeconfig"
        ambient.write_text("stale dev context")
        result = self.invoke("--verify", "--env", "prod", "--region", "us-west-2", env=self.env | {"KUBECONFIG": str(ambient)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.backend.read_text(), "prod/modules/insights/terraform.tfstate")
        self.assertEqual(ambient.read_text(), "stale dev context")
        calls = [shlex.split(call) for call in self.log.read_text().splitlines()]
        self.assertIn("-backend-config=region=us-west-2", calls[0])
        update, read = calls[-2:]
        self.assertEqual(update[update.index("--name") + 1], "adp-prod-eks-cluster")
        self.assertEqual(update[update.index("--region") + 1], "us-west-2")
        self.assertNotEqual(read[read.index("--kubeconfig") + 1], str(ambient))
        self.assertEqual(read[read.index("--context") + 1], "arn:aws:eks:us-west-2:000000000000:cluster/adp-prod-eks-cluster")

    def test_verify_propagates_failures_and_cleans_temporary_config(self):
        for failure, code in (("TEST_INIT_FAIL", 41), ("TEST_OUTPUT_FAIL", 42), ("TEST_KUBECONFIG_FAIL", 43), ("TEST_KUBECTL_FAIL", 44)):
            with self.subTest(failure=failure):
                self.log.unlink(missing_ok=True)
                result = self.invoke("--verify", "--env", "dev", "--region", "us-east-1", env=self.env | {failure: "1"})
                self.assertEqual(result.returncode, code, result.stderr)
                calls = [shlex.split(call) for call in self.log.read_text().splitlines()]
                if code < 43:
                    self.assertFalse(any(call[0] in ("aws", "kubectl") for call in calls))
                else:
                    update = next(call for call in calls if call[0] == "aws")
                    self.assertFalse(pathlib.Path(update[update.index("--kubeconfig") + 1]).exists())

    def test_verify_plan_is_rejected_before_target_access(self):
        result = self.invoke("--verify", "--plan", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_rejects_mutable_images_and_account_mismatch(self):
        result = self.invoke("--emitter", "--image", "registry.example/insights:latest", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists())
        result = self.invoke("--emitter", "--image", IMAGE, "--plan", "--env", "dev", "--region", "us-east-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-var=emitter_image=" + IMAGE, self.log.read_text())
        result = self.invoke("--plan", "--env", "dev", "--region", "us-east-1", env=self.env | {"TEST_ACTIVE_ACCOUNT": "111111111111"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("differs", result.stderr)


if __name__ == "__main__":
    unittest.main()
