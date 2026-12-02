"""S09-AC-01 source, protected artifact, and real pilot consumer contracts."""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = (
    ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
)


class CleanBuildCriterionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import s09_build_source
        import source_reader
        import verify_campaign

        self.producer = s09_build_source
        self.reader = source_reader
        self.consumer = verify_campaign
        self.plan = json.loads(MAPPING.read_bytes())
        self.revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        self.pins = {
            "source_revision": self.revision,
            "definition_revision": "b" * 40,
            "run_id": "123",
            "run_attempt": "1",
            "component_digests": {
                name: "c" * 64 for name in verify_campaign.COMPONENTS
            },
        }
        self.schema = hashlib.sha256(self.producer.SCHEMA.read_bytes()).hexdigest()
        self.lock = json.loads(self.producer.LOCK.read_bytes())
        self.patches_digest = self.producer.verify_poc.patch_inventory(ROOT, self.lock)
        self.manifest = {
            **self.pins,
            "acceptance_mapping_sha256": hashlib.sha256(
                MAPPING.read_bytes()
            ).hexdigest(),
        }

    def build(self):
        images = {}
        for component, digit in (("api", "a"), ("worker", "b")):
            images[component] = {
                "digest": "sha256:" + digit * 64,
                "schema_sha256": self.schema,
                "patches_sha256": self.patches_digest,
                "upstream": self.lock["upstream"]["revision"],
                "platform": self.lock["platform"],
                "runtime": (
                    {
                        "no_dsn_health": True,
                        "linked_provider_functions": 3,
                        "linked_symbols": 3,
                        "linked_function_names": [
                            "plugins/github/api.RemoteScopes", "plugins/jira/api.RemoteScopes",
                            "adp/providers.Discover",
                        ],
                    }
                    if component == "api"
                    else {
                        "verify_package": True,
                        "linked_extractors": 2,
                        "linked_symbols": 2,
                    }
                ),
            }
        return {"revision": self.revision, "images": images}

    def test_two_inspected_builds_and_changed_oracle_refusal(self):
        calls = []

        def verify():
            calls.append(1)
            return self.build()

        receipt = self.producer.observe(self.manifest, self.plan, verify=verify)
        self.assertEqual((len(calls), receipt["outcome"]), (2, "pass"))
        recovery = receipt["observations"]["build_input_recovery"]
        self.assertEqual(recovery["scope"], "build-input-rejection-only")
        self.assertEqual([(probe["input"], probe["component"]) for probe in recovery["probes"]], [
            (case, component) for case in ("moving_upstream_ref", "changed_patch_digest")
            for component in ("api", "worker")])
        self.assertEqual(len(receipt["observations"]["clean_build"]["runs"]), 2)
        row = next(
            row for row in self.plan["criteria"] if row["criterion_id"] == "S09-AC-01"
        )
        reference = {
            "ref": "s09",
            "sha256": hashlib.sha256(json.dumps(receipt).encode()).hexdigest(),
        }
        manifest = {**self.manifest, "criteria": {"S09-AC-01": reference}}

        def readback(reference):
            return json.dumps(receipt).encode()

        summary = self.consumer._criterion_document(
            manifest, {"S09-AC-01": row}, readback, "pilot"
        )
        self.assertEqual(summary["criteria"]["S09-AC-01"]["outcome"], "pass")
        closure = self.consumer._criterion_document(
            manifest, {"S09-AC-01": row}, readback, "closure"
        )
        self.assertEqual(closure["criteria"]["S09-AC-01"]["outcome"], "pass")
        for change in (
            lambda result: result["observations"]["clean_build"]["runs"].pop(),
            lambda result: result["observations"]["clean_build"]["runs"][1][
                "api"
            ].update(schema_sha256="d" * 64),
            lambda result: result["observations"]["clean_build"]["runs"][1][
                "api"
            ].update(patches_sha256="d" * 64),
            lambda result: result["observations"]["clean_build"]["runs"][0][
                "worker"
            ].pop("patches_sha256"),
            lambda result: result["observations"]["clean_build"]["runs"][0]["api"][
                "runtime"
            ].update(no_dsn_health=False),
            lambda result: result["observations"]["clean_build"]["runs"][0]["api"][
                "runtime"
            ].update(linked_function_names=["plugins/github/api.RemoteScopes",
                                           "plugins/jira/api.RemoteScopes", "other.Discover"]),
            lambda result: result.update(outcome="fail"),
        ):
            forged = json.loads(json.dumps(receipt))
            change(forged)
            raw = json.dumps(forged).encode()
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "S09 clean-build"),
            ):
                self.consumer._criterion_document(
                    manifest, {"S09-AC-01": row}, lambda _: raw, "pilot"
                )

    def test_failed_second_build_yields_fail_without_exposing_error(self):
        calls = []

        def verify():
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("private build log must not escape")
            return self.build()

        receipt = self.producer.observe(self.manifest, self.plan, verify=verify)
        self.assertEqual(receipt["outcome"], "fail")
        self.assertEqual(receipt["observations"]["clean_build"]["failed_build"], 2)
        self.assertNotIn("private build log", json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "source revision"):
            self.producer.observe(
                {**self.manifest, "source_revision": "a" * 40}, self.plan, verify=verify
            )
        self.assertEqual(len(calls), 2)

    def test_failed_build_entrypoints_precede_corrected_builds_on_same_pins(self):
        calls = []

        def verify():
            calls.append(1)
            return self.build()

        clean_build = self.producer.observe(self.manifest, self.plan, verify=verify)
        invocation = "f" * 64
        retry = self.producer.retry_receipt(clean_build, self.plan, invocation)
        self.assertEqual((len(calls), retry["criterion_id"], retry["outcome"]),
                         (2, "S09-AC-03", "pass"))
        self.assertEqual(retry["observations"]["build_retry"]["scope"],
                         "same-pinned-source-operation")
        self.assertEqual(len(retry["observations"]["build_retry"]["failed_attempts"]), 4)
        self.assertEqual(len(retry["observations"]["build_retry"]["successful_builds"]), 2)
        self.assertEqual({name: retry[name] for name in self.pins}, self.pins)
        native = {**self.pins, "observations": {"fixture_operation": {"invocation_sha256": invocation}}}
        raw = {"S09-AC-01": json.dumps(clean_build).encode(),
               "S09-AC-03": json.dumps(retry).encode(), "native": json.dumps(native).encode()}
        self.manifest["criteria"] = {
            criterion: {"ref": criterion, "sha256": hashlib.sha256(document).hexdigest()}
            for criterion, document in raw.items() if criterion != "native"
        }
        self.manifest["native_receipt"] = {"ref": "native", "sha256": hashlib.sha256(raw["native"]).hexdigest()}
        rows = {row["criterion_id"]: row for row in self.plan["criteria"]
                if row["criterion_id"] in raw}
        self.assertEqual(self.consumer._criterion_document(
            self.manifest, rows, lambda reference: raw[reference], "pilot")
            ["criteria"]["S09-AC-03"]["outcome"], "pass")

        failed = self.producer.observe(
            self.manifest, self.plan, verify=lambda: (_ for _ in ()).throw(ValueError("failed build")))
        self.assertEqual(self.producer.retry_receipt(failed, self.plan, invocation)["outcome"], "fail")

    def test_false_success_cannot_become_retry_pass_at_producer_or_consumer(self):
        import copy

        clean = self.producer.observe(self.manifest, self.plan, verify=self.build)
        invocation = "f" * 64
        retry = self.producer.retry_receipt(clean, self.plan, invocation)
        false_clean = copy.deepcopy(clean)
        false_clean["observations"]["clean_build"]["runs"] = [{}, {}]
        with self.assertRaisesRegex(ValueError, "component inspection"):
            self.producer.retry_receipt(false_clean, self.plan, invocation)
        native = {**self.pins, "observations": {"fixture_operation": {"invocation_sha256": invocation}}}
        raw = {"S09-AC-01": json.dumps(clean).encode(), "native": json.dumps(native).encode()}
        self.manifest["criteria"] = {"S09-AC-01": {"ref": "S09-AC-01", "sha256": hashlib.sha256(
            raw["S09-AC-01"]).hexdigest()}}
        self.manifest["native_receipt"] = {"ref": "native", "sha256": hashlib.sha256(raw["native"]).hexdigest()}
        row = next(row for row in self.plan["criteria"] if row["criterion_id"] == "S09-AC-03")
        retry["observations"]["build_retry"]["failed_attempts"][0]["exit_code"] = 0
        raw["S09-AC-03"] = json.dumps(retry).encode()
        self.manifest["criteria"]["S09-AC-03"] = {"ref": "S09-AC-03", "sha256": hashlib.sha256(
            raw["S09-AC-03"]).hexdigest()}
        with self.assertRaisesRegex(ValueError, "uncorrelated"):
            self.consumer._criterion_document(self.manifest, {"S09-AC-03": row},
                                              lambda reference: raw[reference], "pilot")

    def test_protected_build_entrypoint_binds_retry_to_native_fixture_before_attempts(self):
        from modules.insights.tests.devlake_poc.test_s07 import NativeRepairReadbackTests

        native = NativeRepairReadbackTests("runTest")
        native.setUp()
        try:
            self.manifest["definition_revision"] = native.config["definition_revision"]
            self.manifest["run_attempt"] = native.config["campaign_run_attempt"]
            native.config["source_revision"] = self.revision
            config = {"gateway": {"node_id": native.config["pilot_node_id"]},
                      "fixture_operation": native.config}
            fixture = {"campaign_run_id": "123", "source_revision": self.revision,
                       "definition_revision": native.config["definition_revision"],
                       "native_worker_consent_ref": "private-test-consent",
                       "fixtures": {"workflow": {
                           "run_id": "500", "run_attempt": 1, "dispatch_revision": "a" * 40,
                           "workflow": ".github/workflows/fixture-release.yml", "job": "deploy",
                           "display_title": "ADP deployment " + native.config["invocation_id"]}}}
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workflow = (ROOT / ".github/workflows/devlake-poc-s09-build-source.yml").read_text()
                build_path = root / re.search(r'--output "\$RUNNER_TEMP/([^"\n]+)"', workflow)[1]
                retry_path = root / re.search(r'--retry-output "\$RUNNER_TEMP/([^"\n]+)"', workflow)[1]
                retry_path.parent.mkdir(mode=0o700, exist_ok=True)
                upload_path = root / re.search(
                    r'name: devlake-s09-ac03-[^\n]+\n\s+path: \$\{\{ runner.temp \}\}/([^\n]+)', workflow)[1]
                paths = {name: root / (name + ".json") for name in ("manifest", "native", "fixture")}
                for name, data in (("manifest", self.manifest), ("native", config), ("fixture", fixture)):
                    paths[name].write_text(json.dumps(data))
                    paths[name].chmod(0o600)
                arguments = ["--manifest", str(paths["manifest"]), "--plan", str(MAPPING),
                             "--output", str(build_path), "--retry-output", str(retry_path),
                             "--native-config", str(paths["native"]), "--fixture-config", str(paths["fixture"])]
                original = self.producer.observe
                with patch.dict(os.environ, GITHUB_ACTIONS="true", GITHUB_REPOSITORY="aws-e/adp",
                                SOURCE_REVISION=self.revision), patch.object(
                        self.producer, "observe", side_effect=lambda manifest, plan: original(
                            manifest, plan, verify=self.build)) as observed:
                    self.producer.main(arguments)
                    self.assertEqual(observed.call_count, 1)
                    retry = json.loads(retry_path.read_bytes())
                    self.assertEqual(retry["observations"]["build_retry"]["native_invocation_sha256"],
                                     hashlib.sha256(native.config["invocation_id"].encode()).hexdigest())
                    self.assertEqual(upload_path, retry_path)
                    self.assertNotEqual(build_path, retry_path)
                    self.assertEqual(upload_path.stat().st_mode & 0o777, 0o600)
                    raw = upload_path.read_bytes()
                    manifest = {**self.manifest, "criteria": {"S09-AC-03": {
                        "ref": "200", "sha256": hashlib.sha256(raw).hexdigest()}}}
                    row = next(row for row in self.plan["criteria"] if row["criterion_id"] == "S09-AC-03")
                    workflow_path = ".github/workflows/devlake-poc-s09-build-source.yml"
                    bindings = {name: {"workflow": ".github/workflows/approved-source.yml", "job": "observe",
                                       "artifact": name + "-{run_id}-{run_attempt}", "dispatch_revision": "d" * 40}
                                for name in ("native", "providers", "S09-AC-03")}
                    bindings["S09-AC-03"].update(workflow=workflow_path,
                                               artifact="devlake-s09-ac03-{run_id}-{run_attempt}")
                    bindings["providers"].update(workflow=".github/workflows/devlake-poc-provider-profile.yml",
                                                artifact="devlake-provider-profile-{run_id}-{run_attempt}")

                    def github(path):
                        prefix = "repos/aws-e/adp/actions/"
                        if path == prefix + "artifacts/200":
                            return json.dumps({"name": "devlake-s09-ac03-300-1", "expired": False,
                                               "workflow_run": {"id": 300, "head_sha": "d" * 40}}).encode()
                        if path == prefix + "runs/300":
                            return json.dumps({"id": 300, "head_sha": "d" * 40, "run_attempt": 1,
                                               "event": "workflow_dispatch", "conclusion": "success",
                                               "path": workflow_path + "@refs/heads/main"}).encode()
                        if path == prefix + "runs/300/attempts/1/jobs?per_page=100":
                            return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "run_id": 300,
                                               "conclusion": "success", "runner_name": "protected-runner"}]}).encode()
                        if path == prefix + "artifacts/200/zip":
                            stream = io.BytesIO()
                            with zipfile.ZipFile(stream, "w") as bundle:
                                bundle.write(upload_path, arcname=upload_path.name)
                            return stream.getvalue()
                        self.fail("unexpected protected source read")

                    reader = self.reader.approved_reader(manifest, {"criteria": [row]}, bindings, request=github)
                    self.assertEqual(reader("200"), raw)
                    paths["fixture"].write_text(json.dumps({**fixture, "campaign_run_id": "999"}))
                    other_arguments = arguments.copy()
                    other_arguments[other_arguments.index("--output") + 1] = str(root / "other.json")
                    with self.assertRaisesRegex(ValueError, "fixture interruption"):
                        self.producer.main(other_arguments)
                    self.assertEqual(observed.call_count, 1)
        finally:
            native.doCleanups()

    def test_rejected_inputs_execute_real_build_entrypoint_before_corrected_builds(self):
        executions = []
        real_run = subprocess.run

        def execute(command, **kwargs):
            result = real_run(command, **kwargs)
            executions.append((command, result))
            return result

        original = self.producer.rejected_build_inputs

        def verify():
            self.assertEqual(len(executions), 4)
            self.assertTrue(all(result.returncode == 1 for _, result in executions))
            return self.build()

        with patch.object(self.producer, "rejected_build_inputs",
                          side_effect=lambda lock, revision: original(lock, revision, execute=execute)):
            observation = self.producer.observe(self.manifest, self.plan, verify=verify)
        self.assertEqual(observation["criterion_id"], "S09-AC-01")
        self.assertNotIn("S09-AC-03", json.dumps(observation))
        for command, _ in executions:
            self.assertEqual(Path(command[0]), ROOT / "modules/connectors/devlake/scripts/build.sh")
            self.assertNotIn("--check", command)
            self.assertFalse(Path(command[command.index("--output") + 1]).exists())

    def test_wrong_rejection_or_leftover_output_is_not_failure_proof(self):
        real_run = subprocess.run
        for fault in ("succeeded", "runner_broken", "oci_output", "staged_source"):
            def execute(command, **kwargs):
                result = real_run(command, **kwargs)
                if fault == "succeeded":
                    result.returncode = 0
                elif fault == "runner_broken":
                    result.stderr = b"missing interpreter\n"
                else:
                    option = "--output" if fault == "oci_output" else "--destination"
                    Path(command[command.index(option) + 1]).mkdir()
                return result

            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "did not reject"):
                self.producer.rejected_build_inputs(self.lock, self.revision, execute=execute)

    def test_protected_entrypoint_produces_private_artifact_consumed_by_pilot(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            artifact = Path(directory) / "observation.json"
            manifest_path.write_text(json.dumps(self.manifest))
            manifest_path.chmod(0o600)
            argv = [
                "--manifest",
                str(manifest_path),
                "--plan",
                str(MAPPING),
                "--output",
                str(artifact),
            ]
            with patch.dict(
                os.environ,
                {"GITHUB_ACTIONS": "false", "GITHUB_REPOSITORY": "aws-e/adp"},
            ):
                with self.assertRaisesRegex(ValueError, "protected S09"):
                    self.producer.main(argv)
            self.assertFalse(artifact.exists())
            real_observe = self.producer.observe
            with (
                patch.dict(
                    os.environ,
                    {
                        "GITHUB_ACTIONS": "true",
                        "GITHUB_REPOSITORY": "aws-e/adp",
                        "SOURCE_REVISION": self.revision,
                    },
                ),
                patch.object(
                    self.producer,
                    "observe",
                    side_effect=lambda manifest, plan: real_observe(
                        manifest, plan, verify=self.build
                    ),
                ),
            ):
                self.producer.main(argv)
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
            raw = artifact.read_bytes()
            receipt = json.loads(raw)
            self.assertEqual(receipt["outcome"], "pass")
            self.manifest["criteria"] = {}
            for row in self.plan["criteria"]:
                if row["story"] == "S08":
                    continue
                criterion_id = row["criterion_id"]
                record = (
                    receipt
                    if criterion_id == "S09-AC-01"
                    else {
                        **self.pins,
                        "criterion_id": criterion_id,
                        "scenario_id": row["scenario_id"],
                        "observer": "controlled-other-row",
                        "evidence_ref": "synthetic-test-only",
                        "outcome": "not-run",
                    }
                )
                data = json.dumps(record, sort_keys=True).encode()
                self.manifest["criteria"][criterion_id] = {
                    "ref": "200" if criterion_id == "S09-AC-01" else criterion_id,
                    "sha256": hashlib.sha256(
                        raw if criterion_id == "S09-AC-01" else data
                    ).hexdigest(),
                }
            bindings = {
                criterion_id: {
                    "workflow": ".github/workflows/approved-source.yml",
                    "job": "observe",
                    "artifact": criterion_id + "-{run_id}-{run_attempt}",
                    "dispatch_revision": "d" * 40,
                }
                for criterion_id in self.manifest["criteria"]
            }
            bindings["S09-AC-01"] = {
                "workflow": ".github/workflows/devlake-poc-s09-build-source.yml",
                "job": "observe",
                "artifact": "devlake-s09-ac01-{run_id}-{run_attempt}",
                "dispatch_revision": "d" * 40,
            }
            bindings["providers"] = {
                "workflow": ".github/workflows/devlake-poc-provider-profile.yml",
                "job": "observe",
                "artifact": "devlake-provider-profile-{run_id}-{run_attempt}",
                "dispatch_revision": "d" * 40,
            }
            bindings["native"] = {
                "workflow": ".github/workflows/approved-source.yml",
                "job": "observe",
                "artifact": "native-{run_id}-{run_attempt}",
                "dispatch_revision": "d" * 40,
            }

            def github(path):
                endpoint = "repos/aws-e/adp/actions/"
                if path == endpoint + "artifacts/200":
                    return json.dumps(
                        {
                            "name": "devlake-s09-ac01-300-1",
                            "expired": False,
                            "workflow_run": {"id": 300, "head_sha": "d" * 40},
                        }
                    ).encode()
                if path == endpoint + "runs/300":
                    return json.dumps(
                        {
                            "id": 300,
                            "head_sha": "d" * 40,
                            "run_attempt": 1,
                            "conclusion": "success",
                            "event": "workflow_dispatch",
                            "path": ".github/workflows/devlake-poc-s09-build-source.yml@refs/heads/main",
                        }
                    ).encode()
                if path == endpoint + "runs/300/attempts/1/jobs?per_page=100":
                    return json.dumps(
                        {
                            "total_count": 1,
                            "jobs": [
                                {
                                    "name": "observe",
                                    "conclusion": "success",
                                    "run_id": 300,
                                    "runner_name": "protected-runner",
                                }
                            ],
                        }
                    ).encode()
                if path == endpoint + "artifacts/200/zip":
                    stream = io.BytesIO()
                    with zipfile.ZipFile(stream, "w") as bundle:
                        bundle.writestr("observation.json", raw)
                    return stream.getvalue()
                raise AssertionError("unexpected source readback")

            self.assertNotEqual(
                self.manifest["source_revision"],
                bindings["S09-AC-01"]["dispatch_revision"],
            )
            reader = self.reader.approved_reader(
                self.manifest, self.plan, bindings, request=github
            )

            def consume(ref):
                if ref == "200":
                    return reader(ref)
                row = next(
                    item
                    for item in self.plan["criteria"]
                    if item["criterion_id"] == ref
                )
                return json.dumps(
                    {
                        **self.pins,
                        "criterion_id": ref,
                        "scenario_id": row["scenario_id"],
                        "observer": "controlled-other-row",
                        "evidence_ref": "synthetic-test-only",
                        "outcome": "not-run",
                    },
                    sort_keys=True,
                ).encode()

            summary = self.consumer.pilot_document(self.manifest, self.plan, consume)
            self.assertEqual(summary["criteria"]["S09-AC-01"]["outcome"], "pass")
            self.assertEqual(
                (summary["required_passed"], summary["required_not_run"]),
                (1, len(self.manifest["criteria"]) - 1)
            )
            self.assertEqual(summary["independent_verification"], "offline-only")
            bindings["S09-AC-01"]["workflow"] = ".github/workflows/approved-source.yml"
            with self.assertRaisesRegex(ValueError, "qualified source workflow"):
                self.reader.approved_reader(
                    self.manifest, self.plan, bindings, request=github
                )

    def test_inspected_oci_binary_probes_api_without_dsn_and_worker_package(self):
        api = (
            ("#!" + sys.executable + "\n").encode()
            + b"""import json, os
from http.server import BaseHTTPRequestHandler, HTTPServer
if any(name.startswith(("AWS_", "DATABASE", "INSIGHTS")) for name in os.environ):
    raise SystemExit(2)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        data = json.dumps({"status": "packaged", "github_model": "github", "jira_model": "jira",
                           "linked_provider_functions": ["github", "jira", "discovery"]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
HTTPServer(("127.0.0.1", int(os.environ["CONNECTOR_API_LISTEN"].split(":")[1])), Handler).serve_forever()
"""
        )
        worker = (
            ("#!" + sys.executable + "\n").encode()
            + b"""import json, sys
if sys.argv[1:] != ["--verify-package"]: raise SystemExit(2)
print(json.dumps({"raw_collector": "api.ApiCollector", "linked_extractors": ["github", "jira"]}))
"""
        )
        real_check_output = subprocess.check_output
        expected = {
            "api": ("plugins/github/api.RemoteScopes", "plugins/jira/api.RemoteScopes", "adp/providers.Discover"),
            "worker": (
                "plugins/github/tasks.ExtractApiIssues",
                "plugins/jira/tasks.ExtractIssues",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            layout = Path(directory)
            digest = "sha256:" + "c" * 64
            (layout / "index.json").write_text(
                json.dumps({"manifests": [{"digest": digest}]})
            )
            for component, binary in (("api", api), ("worker", worker)):
                archive = io.BytesIO()
                with tarfile.open(fileobj=archive, mode="w") as layer:
                    filename = (
                        "connector-api" if component == "api" else "collector-worker"
                    )
                    entry = tarfile.TarInfo("usr/local/bin/" + filename)
                    entry.size = len(binary)
                    layer.addfile(entry, io.BytesIO(binary))
                payload = archive.getvalue()
                manifest = json.dumps(
                    {"layers": [{"digest": "sha256:" + "d" * 64}]}
                ).encode()
                publisher = SimpleNamespace(
                    blob=lambda root, descriptor: (
                        manifest if descriptor["digest"] == digest else payload
                    )
                )

                def checked(arguments, **kwargs):
                    if arguments[:3] == ["go", "tool", "nm"]:
                        return "\n".join("123 T github.com/apache/incubator-devlake/" + name
                                         for name in expected[component])
                    return real_check_output(arguments, **kwargs)

                with patch.object(
                    self.producer.verify_poc.subprocess,
                    "check_output",
                    side_effect=checked,
                ):
                    observation = self.producer.verify_poc.inspect_runtime(
                        layout, digest, component, publisher
                    )
                    self.assertEqual(observation["linked_symbols"], 3 if component == "api" else 2)
                    if component == "api":
                        self.assertEqual(observation["linked_function_names"], list(expected[component]))
                    for wrong_symbols in ("", checked(["go", "tool", "nm"]).replace(
                            expected[component][-1], expected[component][-1] + "Unexpected")):
                        with patch.object(self.producer.verify_poc.subprocess, "check_output",
                                          return_value=wrong_symbols):
                            with self.assertRaisesRegex(ValueError, "lacks linked provider symbols"):
                                self.producer.verify_poc.inspect_runtime(layout, digest, component, publisher)
            self.assertTrue(observation["verify_package"])

    def test_patch_inventory_checks_pinned_workspace_files(self):
        self.assertRegex(self.patches_digest, r"^[0-9a-f]{64}$")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            patches = workspace / self.producer.verify_poc.CONNECTOR / "patches"
            patches.mkdir(parents=True)
            for patch in self.lock["patches"]:
                (patches / patch["path"]).write_bytes(
                    (ROOT / self.producer.verify_poc.CONNECTOR / "patches" / patch["path"]).read_bytes()
                )
            self.assertEqual(self.producer.verify_poc.patch_inventory(workspace, self.lock),
                             self.patches_digest)
            (patches / self.lock["patches"][0]["path"]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "patch inventory differs"):
                self.producer.verify_poc.patch_inventory(workspace, self.lock)
            unsafe = {**self.lock, "patches": [{"path": "../escape.patch", "sha256": "a" * 64}]}
            with self.assertRaisesRegex(ValueError, "patch inventory differs"):
                self.producer.verify_poc.patch_inventory(workspace, unsafe)

    def test_changed_patch_inventory_blocks_producer_pass(self):
        result = self.build()
        result["images"]["api"]["patches_sha256"] = "d" * 64
        receipt = self.producer.observe(self.manifest, self.plan, verify=lambda: result)
        self.assertEqual(receipt["outcome"], "fail")
        self.assertEqual(receipt["observations"]["clean_build"]["failed_build"], 1)

    def test_missing_runtime_probe_blocks_producer_pass(self):
        result = self.build()
        del result["images"]["api"]["runtime"]
        receipt = self.producer.observe(self.manifest, self.plan, verify=lambda: result)
        self.assertEqual(receipt["outcome"], "fail")
        self.assertEqual(receipt["observations"]["clean_build"]["failed_build"], 1)

    def test_workflow_uses_distinct_dispatch_and_pinned_source_revision(self):
        workflow = (
            ROOT / ".github/workflows/devlake-poc-s09-build-source.yml"
        ).read_text()
        self.assertIn("ref: ${{ inputs.source_revision }}", workflow)
        self.assertIn("SOURCE_REVISION: ${{ inputs.source_revision }}", workflow)
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            manifest.write_text(json.dumps(self.manifest))
            manifest.chmod(0o600)
            output = Path(directory) / "observation.json"
            argv = [
                "--manifest",
                str(manifest),
                "--plan",
                str(MAPPING),
                "--output",
                str(output),
            ]
            with patch.dict(
                os.environ,
                {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_REPOSITORY": "aws-e/adp",
                    "SOURCE_REVISION": "d" * 40,
                },
            ):
                with self.assertRaisesRegex(ValueError, "protected source selection"):
                    self.producer.main(argv)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
