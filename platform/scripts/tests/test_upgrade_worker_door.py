"""Offline coverage of retained Door discovery and canonical upgrade ordering."""
import copy
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "platform/scripts"


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


upgrade = module("door_upgrade", SCRIPTS / "upgrade-worker-door.py")
checkpoints = module("door_checkpoints", SCRIPTS / "deploy-checkpoints.py")
ACCOUNT, ENVIRONMENT, REGION = "123456789012", "test", "us-west-2"
SOURCE, DIGEST = "a" * 40, "sha256:" + "b" * 64
LINEAGE = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
ERRORS = (ValueError, upgrade.door.common.InstallError)


def state():
    resources = []
    for address in sorted(upgrade.door.ADDRESSES):
        prefix, kind, name, index = re.fullmatch(r"(?:(module\.[^.]+)\.)?([^.]+)\.([^\[]+)(\[.*\])?", address).groups()
        item = {"attributes": {}}
        if index:
            item["index_key"] = json.loads(index[1:-1])
        attrs = item["attributes"]
        if address in upgrade.door.ROLES:
            name_value = f"adp-{ENVIRONMENT}-worker-door-{upgrade.door.ROLES[address]}"
            attrs.update(name=name_value, arn=f"arn:aws:iam::{ACCOUNT}:role/{name_value}")
        elif address == "aws_s3_bucket.content":
            attrs["bucket"] = f"adp-{ENVIRONMENT}-worker-door-{ACCOUNT}"
        elif address == "kubernetes_namespace_v1.door":
            attrs["metadata"] = [{"name": "agent-context", "labels": {"adp.dev/owner": f"adp-{ENVIRONMENT}-worker-door"}}]
        row = {"mode": "managed", "type": kind, "name": name, "instances": [item]}
        if prefix:
            row["module"] = prefix
        resources.append(row)
    return {"version": 4, "lineage": LINEAGE, "serial": 7, "resources": resources}


def selection():
    return dict(selected=True, source=SOURCE, account=ACCOUNT, environment=ENVIRONMENT, region=REGION,
                profile="fixture", lineage=LINEAGE, state_sha256="c" * 64)


def aws_error(code):
    return ClientError({"Error": {"Code": code, "Message": "fixture"}}, "GetObject")


class DiscoveryTests(unittest.TestCase):
    def select(self, reader, **options):
        return upgrade.select(account=ACCOUNT, environment=ENVIRONMENT, read=reader,
                              **dict(dict(update=True, scope="full", include=False), **options))

    def test_only_missing_key_is_absent_and_original_owner_is_required(self):
        for code in ("NoSuchKey", "AccessDenied", "NoSuchBucket", "ExpiredToken", "404"):
            client = Mock()
            client.get_object.side_effect = aws_error(code)
            with self.subTest(code=code):
                if code == "NoSuchKey":
                    self.assertEqual(upgrade.read_state(client, ACCOUNT, ENVIRONMENT), (None, None))
                else:
                    with self.assertRaises(ClientError):
                        upgrade.read_state(client, ACCOUNT, ENVIRONMENT)
            client.get_object.assert_called_once_with(Bucket=f"adp-terraform-state-{ACCOUNT}",
                Key=f"{ENVIRONMENT}/modules/worker-door/terraform.tfstate", ExpectedBucketOwner=ACCOUNT)

    def test_original_state_read_hashes_exact_bytes_and_closes_stream(self):
        raw = json.dumps(state()).encode()
        stream = io.BytesIO(raw)
        client = SimpleNamespace(get_object=lambda **_: {"Body": stream})
        parsed, digest = upgrade.read_state(client, ACCOUNT, ENVIRONMENT)
        self.assertEqual(parsed, state())
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        self.assertTrue(stream.closed)

    def test_selected_discovery_requires_named_profile_before_saving_or_advancing(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "selection.json"
            previous_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, AWS_PROFILE=""), patch("boto3.Session"), \
                     patch.object(upgrade, "read_state", return_value=(state(), "digest")), \
                     patch.object(upgrade, "source") as source, contextlib.redirect_stderr(io.StringIO()), \
                     contextlib.redirect_stdout(io.StringIO()), \
                     patch("sys.argv", ["upgrade-worker-door.py", "select", "--account", ACCOUNT, "--env", ENVIRONMENT,
                           "--region", REGION, "--selection", str(output), "--update", "--scope", "full"]):
                    with self.assertRaises(SystemExit) as stopped:
                        upgrade.main()
                    self.assertEqual(stopped.exception.code, 1)
                    source.assert_not_called()
                self.assertFalse(output.exists())
            finally:
                os.umask(previous_umask)

    def test_full_update_discovers_but_fresh_and_partial_scopes_do_not_read(self):
        reader = Mock(return_value=(state(), "digest"))
        self.assertTrue(self.select(reader)["selected"])
        self.assertTrue(self.select(reader, scope="dev-box", include=True)["selected"])
        self.assertEqual(reader.call_count, 2)
        for options in ({"update": False}, {"scope": "dev-box"}, {"scope": "other"}):
            reader.reset_mock()
            self.assertFalse(self.select(reader, **options)["selected"])
            reader.assert_not_called()
        for options in ({"update": False}, {"scope": "other"}):
            with self.assertRaisesRegex(ValueError, "requires --update"):
                self.select(reader, include=True, **options)

    def test_absence_never_creates_and_explicit_include_requires_installed(self):
        empty = dict(state(), resources=[])
        for value in (None, empty):
            reader = lambda: (value, "digest")
            self.assertFalse(self.select(reader)["selected"])
            with self.assertRaisesRegex(ValueError, "does not install"):
                self.select(reader, scope="dev-box", include=True)

    def test_malformed_partial_foreign_and_deposed_state_stop_discovery(self):
        for defect in ("version", "serial", "resources", "partial", "foreign", "role", "bucket", "namespace", "deposed", "duplicate"):
            value = state()
            if defect in ("version", "serial", "resources"):
                value[defect] = None
            elif defect == "partial":
                value["resources"] = [row for row in value["resources"] if row["type"] != "aws_s3_bucket"]
            elif defect == "foreign":
                value["resources"].append({"type": "aws_s3_bucket", "name": "foreign", "instances": [{"attributes": {}}]})
            elif defect == "deposed":
                value["resources"][0]["instances"][0]["deposed"] = "old"
            elif defect == "duplicate":
                value["resources"].append(copy.deepcopy(value["resources"][0]))
            else:
                for row in value["resources"]:
                    attrs = row["instances"][0]["attributes"]
                    if defect == "role" and row["type"] == "aws_iam_role":
                        attrs["arn"] = attrs["arn"].replace(ACCOUNT, "999999999999")
                    elif defect == "bucket" and row["type"] == "aws_s3_bucket":
                        attrs["bucket"] = "foreign"
                    elif defect == "namespace" and row["type"] == "kubernetes_namespace_v1":
                        attrs["metadata"][0]["labels"] = {}
            with self.subTest(defect=defect), self.assertRaises(ERRORS):
                self.select(lambda: (value, "digest"))

    def test_failed_canonical_job_replacement_can_resume_without_losing_retained_ownership(self):
        for missing in ({"module.bootstrap"}, {"module.migration"}, {"module.bootstrap", "module.migration"}):
            value = state()
            value["resources"] = [row for row in value["resources"] if row.get("module") not in missing]
            with self.subTest(missing=missing):
                self.assertTrue(self.select(lambda: (value, "digest"))["selected"])
        for resource in state()["resources"]:
            if resource.get("module") in {"module.bootstrap", "module.migration"}:
                continue
            value = state()
            value["resources"].remove(resource)
            with self.subTest(missing=resource["type"]), self.assertRaises(ERRORS):
                self.select(lambda: (value, "digest"))

    def test_denied_image_lookup_and_wrong_provenance_do_not_start_a_build(self):
        client = Mock()
        client.describe_images.side_effect = aws_error("AccessDenied")
        with self.assertRaises(ClientError):
            upgrade.image(client, ACCOUNT, ENVIRONMENT, SOURCE)
        client.describe_images.side_effect = aws_error("ImageNotFoundException")
        self.assertIsNone(upgrade.image(client, ACCOUNT, ENVIRONMENT, SOURCE))
        client.describe_images.side_effect = None
        for rows in ([], [{"imageTags": ["latest"], "imageDigest": DIGEST}],
                     [{"imageTags": [SOURCE], "imageDigest": "latest"}]):
            client.describe_images.return_value = {"imageDetails": rows}
            with self.assertRaisesRegex(ValueError, "provenance"):
                upgrade.image(client, ACCOUNT, ENVIRONMENT, SOURCE)

    def test_sdk_failure_receipt_records_exact_target_without_raw_payload(self):
        args = SimpleNamespace(action="run", account=ACCOUNT, env=ENVIRONMENT, region=REGION)
        for operation, action, resource in (
                ("GetObject", "s3:GetObject", f"arn:aws:s3:::adp-terraform-state-{ACCOUNT}/{ENVIRONMENT}/modules/worker-door/terraform.tfstate"),
                ("DescribeImages", "ecr:DescribeImages", f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/adp-{ENVIRONMENT}-agent-context-context-mcp"),
                ("GetCallerIdentity", "sts:GetCallerIdentity", None)):
            error = ClientError({"Error": {"Code": "AccessDenied", "Message": "private-payload"},
                                 "ResponseMetadata": {"HTTPHeaders": {"Authorization": "private-payload"}}}, operation)
            details = upgrade.failure_details(error, args)
            self.assertEqual(details["aws_operation"], operation)
            self.assertEqual(details["aws_error_code"], "AccessDenied")
            self.assertEqual(details["aws_action"], action)
            self.assertEqual(details.get("resource"), resource)
            self.assertNotIn("private-payload", json.dumps(details))


class RunTests(unittest.TestCase):
    def exercise(self, work, *, missing=False, failure=None, changed_state=False, bad_receipt=False):
        calls, sdk = [], []
        ecr = Mock()
        valid = {"imageDetails": [{"imageTags": [SOURCE], "imageDigest": DIGEST}]}
        ecr.describe_images.side_effect = [aws_error("ImageNotFoundException"), valid] if missing else [valid]
        def client(name, **options):
            sdk.append(name)
            self.assertTrue(options["config"].ignore_configured_endpoint_urls)
            return ecr if name == "ecr" else SimpleNamespace(get_caller_identity=lambda: {"Account": ACCOUNT})
        def execute(argv, directory, name, env):
            calls.append((name, argv, env.copy()))
            if name == failure:
                raise ValueError("injected canonical failure")
            if name == "builder-preview":
                builder = work / "builder"
                builder.mkdir()
                rows = [{"address": address, "change": {"actions": ["no-op"]}} for address in upgrade.door.build.ADDRESSES]
                if failure == "builder-change":
                    rows[0]["change"]["actions"] = ["update"]
                if failure == "builder-empty":
                    rows = []
                upgrade.save(builder / "worker-door-build.plan.json", {"resource_changes": rows})
                upgrade.save(builder / "worker-door-build-install.json", dict(status="planned", source_sha=SOURCE, account_id=ACCOUNT))
            elif name == "deploy":
                (work / "deployment").mkdir()
                upgrade.save(work / "deployment/worker-door-install.json", dict(status="ready", source_sha="wrong" if bad_receipt else SOURCE,
                    account_id=ACCOUNT, stages={"apply": {"status": "passed", "state_lineage": LINEAGE}}))
        self.calls, self.sdk = calls, sdk
        states = [(state(), selection()["state_sha256"]), (state(), "changed" if changed_state else selection()["state_sha256"])]
        with patch.object(upgrade, "source", return_value=SOURCE), patch.object(upgrade, "read_state", side_effect=states), \
             patch.dict(os.environ, AWS_PROFILE="fixture", AWS_ACCESS_KEY_ID="fixture-only",
                        TF_CLI_ARGS="fixture-only", CODEBUILD_BUILDSPEC_OVERRIDE="unselected.yml"):
            upgrade.run(selection(), work, SimpleNamespace(client=client), execute=execute)

    def test_canonical_helpers_build_once_then_migrate_and_verify_before_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            self.exercise(work, missing=True)
            self.assertEqual([row[0] for row in self.calls], ["builder-preview", "image-build", "deploy"])
            preview, build, deploy = [row[1] for row in self.calls]
            self.assertIn("--plan-only", preview)
            self.assertEqual(build[-1], "adp-test-agent-context-context-mcp-build")
            self.assertIn("--require-no-iam-changes", deploy)
            self.assertNotIn("--iam-import-manifest", deploy)
            self.assertEqual(deploy[deploy.index("--image") + 1], f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-test-agent-context-context-mcp@{DIGEST}")
            for _, _, env in self.calls:
                self.assertEqual(env["SOURCE_SHA"], SOURCE)
                self.assertEqual(env["ADP_RELEASE_BUILD"], "true")
                self.assertEqual(env["AWS_PROFILE"], "fixture")
                self.assertEqual(env["STATE_BUCKET"], f"adp-terraform-state-{ACCOUNT}")
                self.assertNotIn("AWS_ACCESS_KEY_ID", env)
                self.assertNotIn("TF_CLI_ARGS", env)
                self.assertNotIn("CODEBUILD_BUILDSPEC_OVERRIDE", env)
            receipt = json.loads((work / "result.json").read_text())
            self.assertEqual(receipt["status"], "ready")
            self.assertEqual(receipt["original_lineage"], LINEAGE)

    def test_existing_source_image_is_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.exercise(Path(temporary))
            self.assertEqual([row[0] for row in self.calls], ["builder-preview", "deploy"])

    def test_builder_build_migration_and_receipt_failures_never_report_ready(self):
        for failure in ("builder-preview", "builder-change", "builder-empty", "image-build", "deploy", "receipt", "state-drift"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                work = Path(temporary)
                with self.assertRaises(ValueError):
                    self.exercise(work, missing=True, failure=failure,
                                  changed_state=failure == "state-drift", bad_receipt=failure == "receipt")
                self.assertFalse((work / "result.json").exists())
                if failure not in ("deploy", "receipt"):
                    self.assertNotIn("deploy", [row[0] for row in self.calls])

    def test_source_or_profile_change_stops_before_cloud_calls(self):
        for source, profile in (("d" * 40, "fixture"), (SOURCE, "other")):
            session = Mock()
            with patch.object(upgrade, "source", return_value=source), patch.dict(os.environ, AWS_PROFILE=profile):
                with self.assertRaises(ValueError):
                    upgrade.run(selection(), Path("unused"), session)
            session.client.assert_not_called()


class OrchestrationTests(unittest.TestCase):
    def test_real_selection_block_does_not_widen_unrelated_partial_scopes(self):
        script = (SCRIPTS / "deploy-all.sh").read_text()
        start = script.index("# Discover only the independent stored-content Door")
        end = script.index('if [ "$CI_MODE" = false ] && [ "$DESTROY" = false ]; then', start)
        block = script[start:end]
        self.assertLess(end, script.index("  deploy_checkpoint_init", end))
        for update, scope_count, include, dev_box, expected in (
                ("false", "0", "false", "false", False),
                ("true", "0", "false", "false", True),
                ("true", "1", "false", "false", False),
                ("true", "1", "false", "true", False),
                ("true", "1", "true", "true", True)):
            with self.subTest(update=update, scopes=scope_count, include=include), tempfile.TemporaryDirectory() as temporary:
                shell = '''set -euo pipefail
SCRIPT_DIR="$1"; ACCOUNT_ID=123456789012; ENVIRONMENT=test; AWS_REGION=us-west-2
WORKER_DOOR_MODE=off; WORKER_DOOR_LINEAGE=-
fail() { exit 1; }
python3() { printf '%s\\n' "$@" > "$TMPDIR/discovery-call"; printf 'on:lineage\\n'; }
'''
                process = subprocess.run(["bash", "-c", shell + block, "fixture", str(SCRIPTS)], capture_output=True, text=True,
                    env=dict(os.environ, TMPDIR=temporary, UPDATE_MODE=update, _SCOPE_COUNT=scope_count,
                             INCLUDE_WORKER_DOOR=include, DEV_BOX_ONLY=dev_box))
                self.assertEqual(process.returncode, 0, process.stderr)
                called = Path(temporary) / "discovery-call"
                self.assertEqual(called.exists(), expected)
                if expected:
                    args = called.read_text().splitlines()
                    self.assertEqual(args[args.index("--scope") + 1], "dev-box" if dev_box == "true" else "full")
                    self.assertEqual("--include" in args, include == "true")

    def test_real_stage_fails_checkpoint_and_halts_gateway_on_canonical_failure(self):
        script = (SCRIPTS / "deploy-all.sh").read_text()
        start = script.index("# Migrate and verify the retained Door")
        end = script.index("# Step 4: Build + deploy gateway", start)
        stage = script[start:end]
        self.assertLess(script.index("if deploy_phase_begin gateway-infra;"), start)
        self.assertLess(end, script.index("if deploy_phase_begin gateway;"))
        for result in (0, 23):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as temporary:
                work = Path(temporary)
                journal = work / "checkpoints.json"
                checkpoints.initialize(journal, {})
                shell = '''set -euo pipefail
SCRIPT_DIR="$1"; DEPLOY_CHECKPOINT_FILE="$2"; WORKER_DOOR_MODE=on
ACCOUNT_ID=123456789012; ENVIRONMENT=test; AWS_REGION=us-west-2
WORKER_DOOR_SELECTION="$3/selection.json"; ROOT_DIR="$3"
source "$SCRIPT_DIR/deploy-checkpoints.sh"
trap 'deploy_checkpoint_exit $?' EXIT
step() { :; }; refresh_credentials() { :; }; fail() { exit 1; }
python3() {
  if [[ "$1" == */upgrade-worker-door.py ]]; then return "$DOOR_EXIT"; fi
  command python3 "$@"
}
'''
                shell += stage + '\nif deploy_phase_begin gateway; then touch "$ROOT_DIR/gateway-started"; deploy_phase_complete; fi\n'
                process = subprocess.run(["bash", "-c", shell, "fixture", str(SCRIPTS), str(journal), str(work)],
                                         capture_output=True, text=True, env=dict(os.environ, DOOR_EXIT=str(result)))
                phases = json.loads(journal.read_text())["phases"]
                self.assertEqual(process.returncode == 0, result == 0, process.stderr)
                self.assertEqual((work / "gateway-started").exists(), result == 0)
                self.assertEqual(phases["worker-door"], "complete" if result == 0 else "failed")
                self.assertEqual(phases["gateway"], "complete" if result == 0 else "pending")

    def test_checkpoint_rejects_changed_source_selection_or_lineage(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.json"
            binding = dict(source=SOURCE, options=f"true:on:{LINEAGE}")
            checkpoints.initialize(path, binding)
            saved = json.loads(path.read_text())
            for phase in checkpoints.PHASES[:checkpoints.PHASES.index("gateway")]:
                saved["phases"][phase] = "complete"
            checkpoints.save(path, saved)
            checkpoints.initialize(path, binding, resume=True)
            self.assertEqual(json.loads(path.read_text())["phases"]["worker-door"], "complete")
            for changed in (dict(binding, source="d" * 40), dict(binding, options=f"false:off:{LINEAGE}"),
                            dict(binding, options="true:on:other-lineage")):
                with self.assertRaisesRegex(ValueError, "options changed"):
                    checkpoints.initialize(path, changed, resume=True)


if __name__ == "__main__":
    unittest.main()
