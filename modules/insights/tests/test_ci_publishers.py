"""Provider-scoped completion publishing through the real report admission path."""

import hashlib
import io
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

import httpx
import yaml

from insights.integrations.ci import github_actions, gitlab_ci
from insights.integrations.ci.github_actions import prepare_junit, publish_retained as publish_github
from insights.integrations.ci.gitlab_ci import publish_retained as publish_gitlab
from insights.integrations.ci.manifest import publish_manifest
from insights.scripts.publish_ci_evidence import publish_report


SHA = "a" * 40
JUNIT = b'<testsuite><testcase name="first"><failure/></testcase><testcase name="first"/></testsuite>'
TIMED_JUNIT = JUNIT.replace(b"<testsuite>", b'<testsuite timestamp="2026-11-01T10:00:00+00:00">')
FAILED_JUNIT = TIMED_JUNIT.replace(b'<testcase name="first"/>', b"")
PREFIX = "/engineering-insights/v2/projects/project-a"
SCOPE = {"INSIGHTS_CI_TENANT_ID": "tenant-a", "INSIGHTS_CI_PROJECT_ID": "project-a",
         "INSIGHTS_CI_SOURCE_CONNECTION_ID": "source-a", "INSIGHTS_CI_ADMISSION_URL": "https://admission.example",
         "INSIGHTS_CI_TOKEN": "fixture", "INSIGHTS_CI_PRODUCT_ID": "product-a"}
GITHUB_RUNNER = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "run-42",
                 "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "verify", "GITHUB_REPOSITORY_ID": "42"}


def source_metadata(**changes):
    return {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
            "source_revision": SHA, "policy_revision": "policy-1", "subject_sha": SHA,
            "produced_at": "2026-11-01T10:00:00Z", "test_source_time": "2026-11-01T10:00:00Z",
            "run_id": "run-42", "run_attempt": 2, "job_id": "verify",
            "tool": {"name": "fixture-runner", "version": "1", "config_revision": "r1"},
            "selection": ["first"], "report": {"format": "junit", "artifact_id": "tests.xml",
                                                "version_id": "v1", "sha256": hashlib.sha256(JUNIT).hexdigest()},
            **changes}


class CIPublisherTests(unittest.TestCase):
    def test_ci_05_01_both_template_entrypoints_accept_a_local_manifest(self):
        github_action = yaml.safe_load((Path(__file__).resolve().parents[1] /
                                        "integrations/ci/github-action/action.yml").read_text())
        gitlab_template = yaml.safe_load((Path(__file__).resolve().parents[1] /
                                          "integrations/ci/gitlab-ci.yml").read_text())
        self.assertIn("--manifest", github_action["runs"]["steps"][0]["run"])
        self.assertIn("--manifest", gitlab_template[".insights-ci-report-publication"]["after_script"][0])
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "reports.json"
            manifest.write_text(json.dumps([{"report": "first.xml", "metadata": "first.json"},
                                             {"report": "second.xml", "metadata": "second.json"}]))
            for module in (github_actions, gitlab_ci):
                with self.subTest(module=module.__name__), patch("sys.argv", ["hook", "--manifest", str(manifest)]), patch.object(
                        module, "publish_retained", return_value={"admission_id": "admit-1", "state": "committed"}
                ) as publish_mock, redirect_stdout(io.StringIO()) as output:
                    module.main()
                self.assertEqual(publish_mock.call_count, 2)
                self.assertEqual(len(output.getvalue().splitlines()), 2)

    def test_ci_05_01_each_hook_admits_all_retained_reports_from_one_manifest(self):
        cases = (("github", publish_github, GITHUB_RUNNER, {}),
                 ("gitlab", publish_gitlab,
                  {"GITLAB_CI": "true", "CI_COMMIT_SHA": SHA, "CI_PIPELINE_ID": "314",
                   "CI_JOB_ID": "159", "CI_PROJECT_ID": "43"},
                  {"run_id": "314", "run_attempt": 1, "job_id": "159"}))
        for provider, hook, runner, identity in cases:
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                run_id = identity.get("run_id", "run-42")
                attempt = identity.get("run_attempt", 2)
                job_id = identity.get("job_id", "verify")
                fixtures = (
                    ("junit", JUNIT, ["first"]),
                    ("cobertura", b'<coverage lines-covered="8" lines-valid="10"/>', []),
                    ("sarif", b'{"version":"2.1.0","runs":[{"results":[{"level":"error"}]}]}', []),
                    ("gate-decision", json.dumps({"subject_sha": SHA, "run_id": run_id,
                                                  "run_attempt": attempt, "job_id": job_id,
                                                  "gate_id": "quality", "decision": "failed"}).encode(), []),
                )
                entries = []
                for kind, raw, selection in fixtures:
                    report_path = Path(directory) / f"{kind}.bin"
                    metadata_path = Path(directory) / f"{kind}.json"
                    report_path.write_bytes(raw)
                    metadata_path.write_text(json.dumps(source_metadata(**identity, selection=selection, report={
                        "format": kind, "artifact_id": report_path.name, "version_id": "v1",
                        "sha256": hashlib.sha256(raw).hexdigest()})))
                    entries.append({"report": str(report_path), "metadata": str(metadata_path)})
                manifest_path = Path(directory) / "reports.json"
                manifest_path.write_text(json.dumps(entries))
                declarations, uploads = [], {}

                def respond(request):
                    if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                        declarations.append(json.loads(request.content))
                        session_id = f"session-{len(declarations)}"
                        return httpx.Response(201, json={"session_id": session_id, "destinations": [
                            f"{PREFIX}/upload-sessions/{session_id}/objects/{index}" for index in range(2)]})
                    if request.method == "PUT":
                        uploads[request.url.path] = request.content
                        return httpx.Response(200)
                    session_id = request.url.path.split("/upload-sessions/")[-1].split("/")[0]
                    if request.method == "GET":
                        session_id = request.url.path.rsplit("/", 1)[-1]
                    return httpx.Response(200, json={"admission_id": session_id, "state": "committed"})

                with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                    receipts = publish_manifest(manifest_path, lambda report, metadata: hook(
                        report, metadata, environment=SCOPE | runner, client=client))
                self.assertEqual(len(receipts), len(fixtures))
                self.assertEqual(len({item["idempotency_key"] for item in declarations}), len(fixtures))
                for index, (kind, raw, selection) in enumerate(fixtures, start=1):
                    self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-{index}/objects/1"], raw)
                    records = [json.loads(line) for line in uploads[
                        f"{PREFIX}/upload-sessions/session-{index}/objects/0"].splitlines()]
                    source = next(row for row in records if row["record_type"] == "source_evidence")
                    self.assertEqual(source["source_system"], provider)
                    self.assertEqual(source["report_details"]["descriptor"]["format"], kind)
                    self.assertEqual(source["subject_sha"], SHA)
                    if not selection:
                        self.assertFalse(any(row["record_type"] == "test_result" for row in records))
                    else:
                        self.assertEqual([row["outcome"] for row in records
                                          if row["record_type"] == "test_result"], ["failed", "passed"])
                manifest_path.write_text(json.dumps(entries * 5))
                with self.assertRaisesRegex(ValueError, "invalid report manifest"):
                    publish_manifest(manifest_path, lambda report, metadata: None)

    def test_ci_05_01_both_hooks_publish_coverage_security_and_gate_bytes(self):
        reports = (
            ("cobertura", b'<coverage lines-covered="8" lines-valid="10"/>', {"coverage": {"covered": 8, "total": 10}}),
            ("sarif", b'{"version":"2.1.0","runs":[{"results":[{"level":"error"}]}]}',
             {"security_findings": {"error": 1}}),
            ("gate-decision", json.dumps({"subject_sha": SHA, "run_id": "run-42", "run_attempt": 2,
                                          "job_id": "verify", "gate_id": "quality", "decision": "failed"}).encode(),
             {"gate": {"gate_id": "quality", "decision": "failed"}}),
        )
        runners = (("github", publish_github, GITHUB_RUNNER, {}),
                   ("gitlab", publish_gitlab,
                    {"GITLAB_CI": "true", "CI_COMMIT_SHA": SHA, "CI_PIPELINE_ID": "314",
                     "CI_JOB_ID": "159", "CI_PROJECT_ID": "43"},
                    {"run_id": "314", "run_attempt": 1, "job_id": "159"}))
        for provider, hook, runner, identity in runners:
            for kind, raw, expected in reports:
                with self.subTest(provider=provider, kind=kind), tempfile.TemporaryDirectory() as directory:
                    if kind == "gate-decision" and provider == "gitlab":
                        raw = json.dumps({"subject_sha": SHA, "run_id": "314", "run_attempt": 1,
                                          "job_id": "159", "gate_id": "quality", "decision": "failed"}).encode()
                    report_path = Path(directory) / "report.bin"
                    metadata_path = Path(directory) / "metadata.json"
                    report_path.write_bytes(raw)
                    metadata_path.write_text(json.dumps(source_metadata(**identity, selection=[], report={
                        "format": kind, "artifact_id": "report.bin", "version_id": "v1",
                        "sha256": hashlib.sha256(raw).hexdigest()})))
                    uploads = {}

                    def respond(request):
                        if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                            return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                                f"{PREFIX}/upload-sessions/session-1/objects/{index}" for index in range(2)]})
                        if request.method == "PUT":
                            uploads[request.url.path] = request.content
                            return httpx.Response(200)
                        return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

                    with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                        hook(report_path, metadata_path, environment=SCOPE | runner, client=client)
                    self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-1/objects/1"], raw)
                    source = next(json.loads(line) for line in uploads[
                        f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()
                        if json.loads(line)["record_type"] == "source_evidence")
                    self.assertEqual(source["source_system"], provider)
                    self.assertEqual(source["subject_sha"], SHA)
                    for key, value in expected.items():
                        self.assertEqual(source["report_details"].get(key, source.get(key)), value)
                    self.assertNotIn("acceptance_assessment", uploads[f"{PREFIX}/upload-sessions/session-1/objects/0"].decode())

    def test_ci_05_03_rejects_foreign_source_and_subject(self):
        for changes in ({"source_scope": "43", "source_system": "gitlab"},
                        {"source_connection_id": "foreign-source"}, {"subject_sha": "b" * 40}):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory:
                report_path = Path(directory) / "tests.xml"
                metadata_path = Path(directory) / "metadata.json"
                report_path.write_bytes(JUNIT)
                metadata_path.write_text(json.dumps(source_metadata(**changes)))
                requests = []

                def respond(request):
                    requests.append(request)
                    return httpx.Response(500)

                with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                    with self.assertRaises(ValueError):
                        publish_github(report_path, metadata_path, environment=SCOPE | GITHUB_RUNNER, client=client)
                self.assertEqual(requests, [])
        with self.assertRaisesRegex(ValueError, "runner identity is required"):
            publish_github(Path("missing"), Path("missing"),
                           environment=SCOPE | {key: value for key, value in GITHUB_RUNNER.items()
                                                if key != "GITHUB_REPOSITORY_ID"})

    def test_ci_05_03_missing_report_is_a_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "missing.xml"
            metadata_path = Path(directory) / "metadata.json"
            metadata_path.write_text(json.dumps(source_metadata()))
            declarations, uploads = [], {}

            def respond(request):
                if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                    declarations.append(json.loads(request.content))
                    return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                        f"{PREFIX}/upload-sessions/session-1/objects/0"]})
                if request.method == "PUT":
                    uploads[request.url.path] = request.content
                    return httpx.Response(200)
                return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                publish_github(report_path, metadata_path, environment=SCOPE | GITHUB_RUNNER, client=client)
            self.assertEqual(len(declarations[0]["objects"]), 1)
            records = [json.loads(line) for line in uploads[
                f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()]
            self.assertEqual([row["record_type"] for row in records], ["source_evidence"])
            self.assertEqual(records[0]["report_details"]["gaps"], ["report_missing"])
            self.assertEqual(records[0]["subject_sha"], SHA)
            self.assertIsNone(records[0]["coverage"])

    def test_ci_05_03_revoked_delegation_denies_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "tests.xml"
            metadata_path = Path(directory) / "metadata.json"
            report_path.write_bytes(JUNIT)
            metadata_path.write_text(json.dumps(source_metadata()))
            requests = []

            def deny(request):
                requests.append(request.method)
                return httpx.Response(403)

            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(deny)) as client:
                with self.assertRaises(httpx.HTTPStatusError):
                    publish_github(report_path, metadata_path, environment=SCOPE | GITHUB_RUNNER, client=client)
            self.assertEqual(requests, ["POST"])
            self.assertEqual(report_path.read_bytes(), JUNIT)

    def test_ci_05_02_failed_job_replays_lost_acknowledgement(self):
        runner = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "run-42",
                  "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "verify", "GITHUB_REPOSITORY_ID": "42",
                  "INSIGHTS_CI_POLICY_REVISION": "policy-1"}
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "lineage.xml"
            metadata_path = Path(directory) / "metadata.json"
            report_path.write_bytes(FAILED_JUNIT)
            first_metadata = prepare_junit(report_path, metadata_path, environment=SCOPE | runner)
            declaration_keys, uploads, manifests = [], {}, []

            def respond(request):
                if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                    declaration_keys.append(json.loads(request.content)["idempotency_key"])
                    return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                        f"{PREFIX}/upload-sessions/session-1/objects/{index}" for index in range(2)]})
                if request.method == "PUT":
                    if request.url.path in uploads:
                        self.assertEqual(uploads[request.url.path], request.content)
                        return httpx.Response(409)
                    uploads[request.url.path] = request.content
                    return httpx.Response(200)
                if request.method == "POST" and request.url.path.endswith("/finalize"):
                    if not manifests:
                        manifests.append(tuple(uploads.values()))
                        raise httpx.ReadError("lost finalize response")
                    self.assertEqual(tuple(uploads.values()), manifests[0])
                return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                with self.assertRaises(httpx.ReadError):
                    publish_github(report_path, metadata_path, environment=SCOPE | runner, client=client)
                self.assertEqual(prepare_junit(report_path, metadata_path, environment=SCOPE | runner), first_metadata)
                receipt = publish_github(report_path, metadata_path, environment=SCOPE | runner, client=client)
            self.assertEqual(receipt["admission_id"], "session-1")
            self.assertEqual(len(manifests), 1)
            self.assertEqual(len(set(declaration_keys)), 1)
            self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-1/objects/1"], FAILED_JUNIT)
            records = [json.loads(line) for line in uploads[
                f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()]
            self.assertEqual([(row["attempt"], row["outcome"]) for row in records
                              if row["record_type"] == "test_result"], [(1, "failed")])

    def test_ci_05_01_workflow_retains_before_controlled_publication(self):
        workflow = yaml.safe_load((Path(__file__).resolve().parents[3] / ".github/workflows/insights-ci.yml").read_text())
        steps = workflow["jobs"]["verify"]["steps"]
        names = [step.get("name") for step in steps]
        retain = names.index("Retain native lineage JUnit report")
        prepare = names.index("Prepare retained JUnit publication metadata when authorized")
        publish = names.index("Admit retained JUnit report when authorized")
        self.assertLess(retain, prepare)
        self.assertLess(prepare, publish)
        self.assertEqual(steps[publish]["uses"], "./modules/insights/integrations/ci/github-action")
        self.assertEqual(steps[retain]["if"], "always()")
        self.assertIn("workflow_dispatch", steps[prepare]["if"])
        self.assertIn("INSIGHTS_CI_PUBLISH_ENABLED", steps[publish]["if"])
        self.assertIn("INSIGHTS_CI_TOKEN", steps[publish]["env"])
        self.assertIn("check-required-ci-publishers.py", next(step["run"] for step in steps
                      if step.get("name") == "Require discovered, passing CI publisher scenarios"))
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "lineage.xml"
            metadata_path = Path(directory) / "metadata.json"
            report_path.write_bytes(TIMED_JUNIT)
            metadata = prepare_junit(report_path, metadata_path, environment=SCOPE | {
                "GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "run-42",
                "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "verify", "GITHUB_REPOSITORY_ID": "42",
                "INSIGHTS_CI_POLICY_REVISION": "policy-1"})
            self.assertEqual(metadata["report"]["sha256"], hashlib.sha256(TIMED_JUNIT).hexdigest())
            self.assertEqual(metadata["selection"], ["first"])
            self.assertEqual(metadata["produced_at"], "2026-11-01T10:00:00Z")
            self.assertEqual(json.loads(metadata_path.read_text()), metadata)

    def test_ci_05_01_required_scenarios_reject_missing_or_skipped_cases(self):
        script = Path(__file__).resolve().parents[1] / "scripts/check-required-ci-publishers.py"
        validator = runpy.run_path(str(script))
        names = ["test_ci_publishers.CIPublisherTests." + name
                 for cases in validator["REQUIRED"].values() for name in cases]
        report = {"selection": names, "results": [
            {"test_id": name, "outcome": "passed"} for name in names]}
        validator["check"](report)
        for missing in names:
            with self.subTest(missing=missing):
                with self.assertRaisesRegex(ValueError, "missing, skipped or failed"):
                    validator["check"]({**report, "results": [item for item in report["results"]
                                                         if item["test_id"] != missing]})

    def test_ci_05_01_gitlab_completion_hook_preserves_coverage_and_job(self):
        template_path = Path(__file__).resolve().parents[1] / "integrations/ci/gitlab-ci.yml"
        template = yaml.safe_load(template_path.read_text())[".insights-ci-report-publication"]
        self.assertIn("modules/insights/integrations/ci/gitlab_ci.py", template["after_script"][0])
        self.assertEqual(template["artifacts"]["when"], "always")
        self.assertIn("insights-report-publication.status", template["artifacts"]["paths"])
        runner = {"GITLAB_CI": "true", "CI_COMMIT_SHA": SHA, "CI_PIPELINE_ID": "314",
                  "CI_JOB_ID": "159", "CI_PROJECT_ID": "43"}
        coverage = b'<coverage lines-covered="8" lines-valid="10"/>'
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "coverage.xml"
            metadata_path = Path(directory) / "metadata.json"
            report_path.write_bytes(coverage)
            metadata_path.write_text(json.dumps({
                "tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
                "source_revision": SHA, "policy_revision": "policy-1", "subject_sha": SHA,
                "produced_at": "2026-11-01T10:00:00Z", "test_source_time": "2026-11-01T10:00:00Z",
                "run_id": "314", "run_attempt": 1, "job_id": "159",
                "tool": {"name": "fixture-coverage", "version": "1", "config_revision": "r1"},
                "selection": [], "report": {"format": "cobertura", "artifact_id": "coverage.xml",
                                          "version_id": "v1", "sha256": hashlib.sha256(coverage).hexdigest()},
            }))
            uploads = {}

            def respond(request):
                if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                    return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                        f"{PREFIX}/upload-sessions/session-1/objects/{index}" for index in range(2)]})
                if request.method == "PUT":
                    uploads[request.url.path] = request.content
                    return httpx.Response(200)
                return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                receipt = publish_gitlab(report_path, metadata_path, environment=SCOPE | runner, client=client)
            self.assertEqual(receipt["admission_id"], "session-1")
            self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-1/objects/1"], coverage)
            source = next(json.loads(line) for line in uploads[
                f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()
                if json.loads(line)["record_type"] == "source_evidence")
            self.assertEqual((source["source_system"], source["source_scope"], source["subject_sha"]),
                             ("gitlab", "43", SHA))
            self.assertEqual(source["coverage"], {"covered": 8, "total": 10})
            self.assertEqual(source["report_details"]["job_id"], "159")

    def test_ci_05_01_github_completion_hook_uses_retained_report(self):
        action_path = Path(__file__).resolve().parents[1] / "integrations/ci/github-action/action.yml"
        action = yaml.safe_load(action_path.read_text())
        self.assertEqual(action["runs"]["using"], "composite")
        self.assertIn("modules/insights/integrations/ci/github_actions.py", action["runs"]["steps"][0]["run"])
        runner = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "run-42",
                  "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "verify", "GITHUB_REPOSITORY_ID": "42"}
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "junit.xml"
            metadata_path = Path(directory) / "metadata.json"
            report_path.write_bytes(JUNIT)
            metadata_path.write_text(json.dumps({
                "tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
                "source_revision": SHA, "policy_revision": "policy-1", "subject_sha": SHA,
                "produced_at": "2026-11-01T10:00:00Z", "test_source_time": "2026-11-01T10:00:00Z",
                "run_id": "run-42", "run_attempt": 2, "job_id": "verify",
                "tool": {"name": "fixture-runner", "version": "1", "config_revision": "r1"},
                "selection": ["first"], "report": {"format": "junit", "artifact_id": "tests.xml",
                                                    "version_id": "v1", "sha256": hashlib.sha256(JUNIT).hexdigest()},
            }))
            uploads = {}

            def respond(request):
                if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                    return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                        f"{PREFIX}/upload-sessions/session-1/objects/{index}" for index in range(2)]})
                if request.method == "PUT":
                    uploads[request.url.path] = request.content
                    return httpx.Response(200)
                return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                receipt = publish_github(report_path, metadata_path, environment=SCOPE | runner, client=client)
            self.assertEqual(receipt["admission_id"], "session-1")
            self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-1/objects/1"], JUNIT)
            source = next(json.loads(line) for line in uploads[
                f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()
                if json.loads(line)["record_type"] == "source_evidence")
            self.assertEqual((source["source_system"], source["source_scope"], source["subject_sha"]),
                             ("github", "42", SHA))

    def test_ci_05_01_publisher_retains_native_identity_and_exact_bytes(self):
        runners = (
            ({"INSIGHTS_CI_PROVIDER": "github", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "run-42",
              "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "verify", "GITHUB_REPOSITORY_ID": "42"},
             "github", "run-42", 2, "verify", "42"),
            ({"INSIGHTS_CI_PROVIDER": "gitlab", "GITLAB_CI": "true", "CI_COMMIT_SHA": SHA,
              "CI_PIPELINE_ID": "314", "CI_JOB_ID": "159", "CI_PROJECT_ID": "43"},
             "gitlab", "314", 1, "159", "43"),
        )
        for runner, provider, run_id, attempt, job_id, scope in runners:
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                report_path = Path(directory) / "junit.xml"
                metadata_path = Path(directory) / "metadata.json"
                report_path.write_bytes(JUNIT)
                descriptor = {"format": "junit", "artifact_id": "tests.xml", "version_id": "v1",
                              "sha256": hashlib.sha256(JUNIT).hexdigest()}
                metadata_path.write_text(json.dumps({
                    "tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
                    "source_revision": SHA, "policy_revision": "policy-1", "subject_sha": SHA,
                    "produced_at": "2026-11-01T10:00:00Z", "test_source_time": "2026-11-01T10:00:00Z",
                    "run_id": run_id, "run_attempt": attempt, "job_id": job_id,
                    "tool": {"name": "fixture-runner", "version": "1", "config_revision": "r1"},
                    "selection": ["first"], "report": descriptor,
                }))
                declarations, uploads = [], {}

                def respond(request):
                    if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                        declarations.append(json.loads(request.content))
                        return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                            f"{PREFIX}/upload-sessions/session-1/objects/{index}" for index in range(2)]})
                    if request.method == "PUT":
                        uploads[request.url.path] = request.content
                        return httpx.Response(200)
                    return httpx.Response(200, json={"admission_id": "session-1", "state": "committed"})

                with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
                    receipt = publish_report(report_path, metadata_path, environment=SCOPE | runner, client=client)
                self.assertEqual(receipt["admission_id"], "session-1")
                self.assertEqual(uploads[f"{PREFIX}/upload-sessions/session-1/objects/1"], JUNIT)
                self.assertEqual(declarations[0]["objects"][1]["report"], descriptor)
                records = [json.loads(line) for line in uploads[f"{PREFIX}/upload-sessions/session-1/objects/0"].splitlines()]
                self.assertEqual({(row["source_system"], row["source_scope"]) for row in records},
                                 {(provider, scope)})
                run = next(row for row in records if row["record_type"] == "test_run")
                self.assertEqual((run["source_run_id"], run["source_attempt"], run["source_revision"]),
                                 (run_id, attempt, SHA))
                self.assertEqual([(row["attempt"], row["outcome"]) for row in records
                                  if row["record_type"] == "test_result"], [(1, "failed"), (2, "passed")])
                self.assertEqual(records[-1]["report_details"]["job_id"], job_id)


if __name__ == "__main__":
    unittest.main()
