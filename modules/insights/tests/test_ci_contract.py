"""Offline checks for the independent Insights CI routing contract."""

import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile


ROOT = pathlib.Path(__file__).resolve().parents[3]


def pull_request_paths(workflow):
    source = (ROOT / ".github" / "workflows" / workflow).read_text()
    match = re.search(r"(?m)^  pull_request:\s*\n(?P<body>(?:    .*\n|\n)*)", source)
    if not match:
        raise AssertionError(f"{workflow} has no pull_request filter")
    return re.findall(r"(?m)^      - ['\"]([^'\"]+)['\"]", match.group("body"))


class InsightsCiContractTest(unittest.TestCase):
    def test_insights_only_change_triggers_insights_ci(self):
        paths = pull_request_paths("insights-ci.yml")
        self.assertIn("modules/insights/**", paths)
        self.assertTrue(any(fnmatch.fnmatch("modules/insights/emitter/service.py", path) for path in paths))
        self.assertFalse(any(fnmatch.fnmatch("modules/gateway/src/app.py", path) for path in paths))

    def test_insights_only_change_does_not_trigger_gateway_ci(self):
        paths = pull_request_paths("gateway-ci.yml")
        self.assertFalse(any(fnmatch.fnmatch("modules/insights/emitter/service.py", path) for path in paths))

    def test_deployment_requires_explicit_dispatch_and_never_runs_on_merge(self):
        source = (ROOT / ".github/workflows/insights-deploy.yml").read_text()
        self.assertIsNone(re.search(r"(?m)^  (push|pull_request|workflow_run):", source))
        self.assertIn("  workflow_dispatch:", source)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", source)

    def test_schema_design_changes_trigger_insights_ci(self):
        paths = pull_request_paths("insights-ci.yml")
        self.assertIn("docs/engineering-insights/architecture.md", paths)
        self.assertIn("docs/engineering-insights/lineage-schema.md", paths)

    def test_ci_keeps_module_and_schema_validation_jobs(self):
        source = (ROOT / ".github/workflows/insights-ci.yml").read_text()
        self.assertNotIn("<<<<<<<", source)
        for job, commands in {
            "verify": ("publish_ci_evidence.py run-tests", "publish_ci_evidence.py publish",
                       "bash -n modules/insights/deploy.sh",
                       "terraform validate", "terraform test"),
            "validate-lineage": ("pip install -r modules/insights/schemas/requirements.txt",
                                 "unittest discover -s modules/insights/schemas",
                                 "python modules/insights/schemas/validate.py",
                                 "python modules/insights/schemas/check_traceability.py"),
        }.items():
            with self.subTest(job=job):
                match = re.search(rf"(?ms)^  {job}:\n(?P<body>.*?)(?=^  [a-z][a-z0-9-]*:|\Z)", source)
                self.assertIsNotNone(match)
                for command in commands:
                    self.assertIn(command, match.group("body"))

    def test_history_scenarios_fail_ci_if_missing_or_skipped(self):
        workflow = (ROOT / ".github/workflows/insights-ci.yml").read_text()
        self.assertIn('scripts/check-required-history-tests.py "$RUNNER_TEMP/insights-tests.json"', workflow)
        spec = importlib.util.spec_from_file_location("history_check", ROOT / "modules/insights/scripts/check-required-history-tests.py")
        history_check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(history_check)
        selection = ["test_story_trace_dataset.StoryTraceDatasetTest." + name
                     for name in history_check.REQUIRED]
        selection += ["test_story_trace_integration.StoryTraceIntegrationTest." + name
                      for name in history_check.REQUIRED_TRACE.values()]
        selection += ["test_publication_refresh.CommittedIndexTest." + name
                      for names in history_check.REQUIRED_REFRESH.values() for name in names]
        selection += ["test_jira_snapshot.JiraSnapshotTest." + name
                      for names in history_check.REQUIRED_JIRA.values() for name in names]
        selection += sorted(history_check.REQUIRED_DORA)
        report = {"selection": selection,
                  "results": [{"test_id": test_id, "outcome": "passed"} for test_id in selection]}
        history_check.check(report)
        with self.assertRaisesRegex(ValueError, "required history scenarios"):
            history_check.check({**report, "selection": selection[1:]})
        with self.assertRaisesRegex(ValueError, "required history scenarios"):
            history_check.check({**report, "results": [*report["results"][1:],
                                             {"test_id": selection[0], "outcome": "skipped"}]})
        for scenario in history_check.REQUIRED_TRACE.values():
            test_id = "test_story_trace_integration.StoryTraceIntegrationTest." + scenario
            with self.subTest(scenario=scenario):
                with self.assertRaisesRegex(ValueError, "required history scenarios"):
                    history_check.check({**report, "selection": [item for item in selection if item != test_id]})
                with self.assertRaisesRegex(ValueError, "required history scenarios"):
                    history_check.check({**report, "results": [item for item in report["results"]
                                         if item["test_id"] != test_id] + [{"test_id": test_id, "outcome": "skipped"}]})
        for scenario, names in history_check.REQUIRED_REFRESH.items():
            for name in names:
                test_id = "test_publication_refresh.CommittedIndexTest." + name
                with self.subTest(scenario=scenario, name=name):
                    with self.assertRaisesRegex(ValueError, "required history scenarios"):
                        history_check.check({**report, "selection": [item for item in selection if item != test_id]})
                    with self.assertRaisesRegex(ValueError, "required history scenarios"):
                        history_check.check({**report, "results": [item for item in report["results"]
                                             if item["test_id"] != test_id] +
                                             [{"test_id": test_id, "outcome": "skipped"}]})

        for scenario, names in history_check.REQUIRED_JIRA.items():
            for name in names:
                test_id = "test_jira_snapshot.JiraSnapshotTest." + name
                with self.subTest(scenario=scenario, name=name):
                    with self.assertRaisesRegex(ValueError, "required history scenarios"):
                        history_check.check({**report, "selection": [item for item in selection if item != test_id]})
                    with self.assertRaisesRegex(ValueError, "required history scenarios"):
                        history_check.check({**report, "results": [item for item in report["results"]
                                             if item["test_id"] != test_id] +
                                             [{"test_id": test_id, "outcome": "skipped"}]})

        for test_id in history_check.REQUIRED_DORA:
            with self.subTest(dora_scenario=test_id):
                with self.assertRaisesRegex(ValueError, "required history scenarios"):
                    history_check.check({**report, "selection": [item for item in selection if item != test_id]})
                with self.assertRaisesRegex(ValueError, "required history scenarios"):
                    history_check.check({**report, "results": [item for item in report["results"]
                        if item["test_id"] != test_id] + [{"test_id": test_id, "outcome": "skipped"}]})

    def test_jira_go_scenarios_fail_ci_if_missing_or_skipped(self):
        spec = importlib.util.spec_from_file_location(
            "collection_check", ROOT / "modules/insights/poc/devlake/scripts/check_collection_contracts.py")
        collection_check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collection_check)
        for expected in collection_check.JIRA_CASES.values():
            cases = [{"Action": "pass", "Test": name} for name in expected]
            passed = "\n".join(json.dumps(case) for case in cases)
            collection_check.require_jira_cases(passed, expected)
            missing = "\n".join(json.dumps(case) for case in cases[1:])
            with self.assertRaisesRegex(ValueError, "required Jira Go scenarios"):
                collection_check.require_jira_cases(missing, expected)
            skipped = "\n".join(json.dumps({**case, "Action": "skip"}) if index == 0 else json.dumps(case)
                                for index, case in enumerate(cases))
            with self.assertRaisesRegex(ValueError, "required Jira Go scenarios"):
                collection_check.require_jira_cases(skipped, expected)
            subtest_skip = passed + "\n" + json.dumps({"Action": "skip", "Test": cases[0]["Test"] + "/denial"})
            with self.assertRaisesRegex(ValueError, "required Jira Go scenarios"):
                collection_check.require_jira_cases(subtest_skip, expected)

    def test_image_build_uses_cloud_free_transport_on_arc(self):
        source = (ROOT / ".github/workflows/insights-ci.yml").read_text()
        build = source.split("  build-images:\n", 1)[1].split("  verify:\n", 1)[0]
        self.assertIn("runs-on: arc-runner-org", build)
        self.assertIn("prepare-smoke-source.py", build)
        self.assertIn('qemu-system-x86 qemu-utils genisoimage', build)
        self.assertIn('python3 modules/insights/ci/smoke-vm.py "$RUNNER_TEMP/insights-smoke.zip"', build)
        self.assertNotIn('aws ', build)
        self.assertNotIn('codebuild', build)
        self.assertNotIn('docker ', build)
        self.assertNotIn('trusted-deployment', build)
        self.assertNotIn('id-token: write', build)
        inventory = json.loads((ROOT / "platform/automation-infra/ordinary-workflow-aws.json").read_text())
        self.assertNotIn("insights-ci.yml/build-images", inventory)

    def test_smoke_source_contains_only_publisher_contexts_and_build_commands(self):
        spec = importlib.util.spec_from_file_location("smoke_source", ROOT / "modules/insights/scripts/prepare-smoke-source.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        check_output = subprocess.check_output

        def tracked_fixture(command, **kwargs):
            if command[:2] == ["git", "show"]:
                self.assertTrue(command[2].startswith("HEAD:modules/insights/ci/"))
                return b"tracked fixture build command"
            return check_output(command, **kwargs)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(module.subprocess, "check_output", side_effect=tracked_fixture):
            output = pathlib.Path(directory) / "source.zip"
            module.prepare(output)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(set(archive.namelist()), {
                    "insights-emitter-context.tar", "insights-worker-context.tar",
                    "modules/insights/ci/smoke-images.sh",
                })
                for service in ("emitter", "worker"):
                    with tarfile.open(fileobj=io.BytesIO(archive.read(f"insights-{service}-context.tar"))) as context:
                        paths = [entry.name for entry in context.getmembers() if entry.isfile()]
                        self.assertIn(f"modules/insights/{service}/Dockerfile", paths)
                        self.assertIn(f"modules/insights/{service}/server.py", paths)
                        self.assertIn("modules/insights/emitter/registry_runtime.py", paths)
                        self.assertFalse(any(".git/" in path or ".env" in path for path in paths))
                        allowed = module.publisher.EMITTER_CONTEXT_PATHS if service == "emitter" else module.publisher.WORKER_CONTEXT_PATHS
                        self.assertTrue(all(any(path == entry or path.startswith(entry + "/") for entry in allowed) for path in paths))

    def test_vm_build_has_no_host_credentials_mounts_or_privilege_and_requires_success(self):
        spec = importlib.util.spec_from_file_location("smoke_vm", ROOT / "modules/insights/ci/smoke-vm.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            image = workspace / "image.qcow2"
            image.write_bytes(b"pinned image")
            source = workspace / "source.zip"
            source.write_bytes(b"tracked contexts")
            module.IMAGE_SHA512 = hashlib.sha512(image.read_bytes()).hexdigest()

            def execute(command, **kwargs):
                self.assertIn(command[0], ("qemu-img", "genisoimage", "qemu-system-x86_64"))
                self.assertEqual(set(kwargs["env"]), {"PATH", "HOME", "LANG"})
                self.assertNotEqual(kwargs["env"]["HOME"], os.environ["HOME"])
                if command[0] == "genisoimage":
                    seed = pathlib.Path(command[-1])
                    self.assertEqual({path.name for path in seed.iterdir()}, {"source.zip", "user-data", "meta-data"})
                    self.assertEqual((seed / "source.zip").read_bytes(), source.read_bytes())
                    config = json.loads((seed / "user-data").read_text().split("\n", 1)[1])
                    self.assertEqual(config["datasource_list"], ["NoCloud"])
                    self.assertIn("docker=28.3.3-r5", config["write_files"][0]["content"])
                if command[0] == "qemu-system-x86_64":
                    self.assertEqual(command[command.index("-accel") + 1], "tcg")
                    self.assertEqual(command[command.index("-nic") + 1], "user,model=virtio-net-pci")
                    self.assertIn("on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny", command)
                    self.assertIn("isa-debug-exit,iobase=0x501,iosize=0x01", command)
                    self.assertNotIn("-virtfs", command)
                    self.assertNotIn("-fsdev", command)
                    self.assertNotIn("-enable-kvm", command)
                    self.assertEqual(kwargs["timeout"], 1500)
                    self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                    if outcome == "timeout":
                        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                    return subprocess.CompletedProcess(command, 85 if outcome == "passed" else 1 if outcome == "boot-error" else 0)
                return subprocess.CompletedProcess(command, 0)

            with mock.patch.object(module.subprocess, "run", side_effect=execute), mock.patch.dict(os.environ, {
                "AWS_ACCESS_KEY_ID": "not-forwarded", "AWS_WEB_IDENTITY_TOKEN_FILE": "/not-forwarded",
                "DOCKER_HOST": "ssh://not-forwarded", "GITHUB_TOKEN": "not-forwarded",
            }):
                for outcome in ("passed", "normal-shutdown", "boot-error", "timeout"):
                    with self.subTest(outcome=outcome):
                        if outcome == "passed":
                            module.smoke(source, image)
                        else:
                            with self.assertRaises(subprocess.TimeoutExpired if outcome == "timeout" else RuntimeError):
                                module.smoke(source, image)
                image.write_bytes(b"unexpected image")
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    module.smoke(source, image)

    def test_smoke_commands_build_both_contexts_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            docker = workspace / "docker"
            docker.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, sys
with pathlib.Path(os.environ["CALLS"]).open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "build":
    assert sys.stdin.read() in ("emitter", "worker")
if os.environ.get("FAIL") == sys.argv[1]:
    sys.exit(7)
''')
            docker.chmod(0o755)
            for service in ("emitter", "worker"):
                (workspace / f"insights-{service}-context.tar").write_text(service)
            log = workspace / "calls"
            env = {"PATH": f"{workspace}:{os.environ['PATH']}", "CALLS": str(log)}
            script = ROOT / "modules/insights/ci/smoke-images.sh"
            result = subprocess.run(["bash", str(script)], cwd=workspace, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            commands = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([command[0] for command in commands], ["build", "run", "build", "run"])
            for command in (commands[1], commands[3]):
                self.assertEqual(command[command.index("--network") + 1], "none")
                self.assertIn("AWS_ACCESS_KEY_ID=testing", command)
                self.assertIn("AWS_EC2_METADATA_DISABLED=true", command)
                self.assertNotIn("-v", command)
            for failure in ("build", "run"):
                log.unlink()
                result = subprocess.run(["bash", str(script)], cwd=workspace, env=env | {"FAIL": failure}, capture_output=True)
                self.assertEqual(result.returncode, 7)
                self.assertEqual(len(log.read_text().splitlines()), 1 if failure == "build" else 2)

    def test_rollout_uses_selected_kubeconfig_in_a_clean_environment(self):
        source = (ROOT / ".github/workflows/insights-deploy.yml").read_text()
        step = source.split("      - name: Observe selected ready workload\n", 1)[1].split("      - name:", 1)[0]
        script = "\n".join(line[10:] for line in step.split("        run: |\n", 1)[1].splitlines())
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            for command in ("aws", "kubectl"):
                executable = workspace / command
                executable.write_text(f"#!{sys.executable}\n" + '''
import os, pathlib, sys
args = sys.argv[1:]
config = pathlib.Path(args[args.index("--kubeconfig") + 1])
assert config == pathlib.Path(os.environ["RUNNER_TEMP"]) / "insights-kubeconfig"
if pathlib.Path(sys.argv[0]).name == "aws":
    config.write_text("selected cluster")
else:
    assert config.read_text() == "selected cluster"
    assert "deployment/insights-" + os.environ["ADP_STAGE"] in args
    pathlib.Path(os.environ["RUNNER_TEMP"], "observed").touch()
''')
                executable.chmod(0o755)
            for stage in ("emitter", "worker"):
                env = {"PATH": f"{workspace}:{os.environ['PATH']}", "RUNNER_TEMP": str(workspace),
                       "GITHUB_ENV": str(workspace / "environment"), "ADP_ENVIRONMENT": "dev",
                       "AWS_REGION": "us-east-1", "ADP_STAGE": stage}
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((workspace / "observed").exists())
                self.assertIn(f"KUBECONFIG={workspace}/insights-kubeconfig", (workspace / "environment").read_text())
                (workspace / "observed").unlink()


if __name__ == "__main__":
    unittest.main()
