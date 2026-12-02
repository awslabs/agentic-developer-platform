"""Controlled mounted-route and independently read durable admission fixtures."""

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator

from test_registry_runtime import GatewayFixture, PRODUCT, PROJECT, TENANT, SharedS3
from test_usage_contract import line, page


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "emitter"))
sys.path.insert(0, str(ROOT.parents[1] / "libs/python/adp-common/src"))
import upload_sessions
from s3_admission import S3Admission, S3UsageSink
from usage_adapter import UsageAdapter, UsageAdmissionError

SOURCE = "example.external"
HEADERS = {"Authorization": "Bearer accepted"}
BASE = f"/engineering-insights/v2/projects/{PROJECT}"
OTHER_PROJECT = "example-project-b"
OTHER_BASE = f"/engineering-insights/v2/projects/{OTHER_PROJECT}"


class TwoProjectGateway(GatewayFixture):
    def open(self, request, timeout=30):
        path = urlsplit(request.full_url).path
        other = f"/v1/products/{PRODUCT}/projects/{OTHER_PROJECT}"
        if path == other:
            return io.BytesIO(json.dumps({"tenant_id": TENANT, "project_id": OTHER_PROJECT}).encode())
        if path == other + "/bindings":
            return io.BytesIO(json.dumps({"items": self.bindings, "next_cursor": None}).encode())
        return super().open(request, timeout)


class AdmissionS3(SharedS3):
    def delete_object(self, *, Key, **kwargs):
        self._file(Key).unlink(missing_ok=True)
        Path(str(self._file(Key)) + ".lock").unlink(missing_ok=True)


def records(*ids, project=PROJECT, source=SOURCE):
    return b"".join(json.dumps({"tenant_id": TENANT, "project_id": project,
                                "source_connection_id": source, "record_id": record_id},
                               sort_keys=True).encode() + b"\n" for record_id in ids)


def declaration(*contents):
    return {"product_id": PRODUCT, "source_connection_id": SOURCE,
            "source_revision": "source-fixed-1", "policy_revision": "policy-fixed-1",
            "idempotency_key": "run-fixed-1",
            "objects": [{"name": f"{index}.jsonl", "sha256": hashlib.sha256(content).hexdigest(),
                         "size": len(content), "record_count": len(content.splitlines()),
                         "media_type": "application/x-ndjson", "schema_version": "admission-v2"}
                        for index, content in enumerate(contents)]}


def report_declaration(trace, report):
    payload = declaration(trace)
    report_hash = hashlib.sha256(report).hexdigest()
    payload["objects"].append({"name": "junit.xml", "sha256": report_hash, "size": len(report),
                               "record_count": 0, "media_type": "application/xml",
                               "schema_version": "report-evidence-v1",
                               "report": {"format": "junit", "artifact_id": "run-1/job-1/junit",
                                          "version_id": "attempt-1", "sha256": report_hash}})
    return payload


def trace_with_report(report):
    record = json.loads(records("r1"))
    artifact = report_declaration(records("r1"), report)["objects"][1]["report"]
    record["report"] = {key: artifact[key] for key in ("artifact_id", "version_id", "sha256")}
    return json.dumps(record).encode() + b"\n"


class AdmissionContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.storage = AdmissionS3(self.directory.name)
        self.gateway = TwoProjectGateway()
        self.gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": SOURCE}}}]
        config = {"AWS_REGION": "us-east-1", "L5_INSIGHTS_EVIDENCE_BUCKET": "example-bucket",
                  "L5_INSIGHTS_EVIDENCE_KMS_KEY": "example-key", "INSIGHTS_GATEWAY_URL": "https://gateway.example",
                  "INSIGHTS_PROFILE_URL": "https://gateway.example/v1/products",
                  "INSIGHTS_CATALOG_URL": "https://gateway.example/v1/catalog",
                  "INSIGHTS_ADMISSION_ENABLED": "true"}
        environment = patch.dict(os.environ, config)
        environment.start()
        self.addCleanup(environment.stop)
        self.restart()

    def restart(self):
        spec = importlib.util.spec_from_file_location("insights_admission_installed", ROOT / "emitter/server.py")
        server = importlib.util.module_from_spec(spec)
        with patch("boto3.client", return_value=self.storage):
            spec.loader.exec_module(server)
        server.registry_authority().opener = self.gateway.open
        self.app = server.app
        self.sink = server.registry_sink()

    def request(self, method, url, *, json_body=None, content=None):
        async def call():
            async with AsyncClient(transport=ASGITransport(app=self.app, raise_app_exceptions=False),
                                   base_url="http://test") as client:
                return await client.request(method, url, headers=HEADERS, json=json_body, content=content)
        return asyncio.run(call())

    def start(self, *contents, payload=None):
        return self.request("POST", BASE + "/upload-sessions", json_body=payload or declaration(*contents))

    def uploaded(self, response, *contents):
        for destination, content in zip(response.json()["destinations"], contents):
            self.assertEqual(self.request("PUT", destination, content=content).status_code, 204)

    def manifest(self, session_id):
        return self.sink.upload_manifest(TENANT, PROJECT, session_id)

    @contextmanager
    def paused_finalize(self, path, method, *, after=False, matches=None):
        entered, release = Event(), Event()
        original = getattr(S3Admission, method)

        def barrier(*args, **kwargs):
            result = original(*args, **kwargs) if after else None
            if not entered.is_set() and (matches is None or matches(*args, **kwargs)):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("finalizer barrier timed out")
            return result if after else original(*args, **kwargs)

        with patch.object(S3Admission, method, barrier), ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.request, "POST", path)
            try:
                self.assertTrue(entered.wait(10), "finalizer did not reach barrier")
                yield pending
            finally:
                release.set()

    def test_native_sources_require_verified_registry_ingestion(self):
        self.gateway.catalog_granted = False
        self.gateway.is_admin = False
        self.gateway.bindings = []
        denied = self.request("POST", f"/engineering-insights/v1/projects/{PROJECT}/registry/products/{PRODUCT}/catalog",
                              json_body={"reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(denied.status_code, 403, denied.text)
        for source in ("adp.catalog", "adp.profile"):
            with self.subTest(source=source):
                raw = records("r1", source=source)
                payload = declaration(raw)
                payload.update(source_connection_id=source, idempotency_key=source)
                response = self.start(raw, payload=payload)
                self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

    def test_external_upload_cannot_smuggle_native_records_or_references(self):
        self.gateway.catalog_granted = False
        self.gateway.is_admin = False
        for source in ("adp.catalog", "adp.profile"):
            for nested in (False, True):
                with self.subTest(source=source, nested=nested):
                    record = json.loads(records("r1", source=source))
                    if nested:
                        record = {**json.loads(records("r2")), "references": [record]}
                    raw = json.dumps(record).encode() + b"\n"
                    payload = declaration(raw)
                    payload["idempotency_key"] = f"{source}-{nested}"
                    session = self.start(raw, payload=payload)
                    self.uploaded(session, raw)
                    session_id = session.json()["session_id"]
                    response = self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize")
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertIsNone(self.manifest(session_id))
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

    def test_revoked_session_fences_inflight_finalizer_after_regrant(self):
        raw = records("r1")
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        with self.paused_finalize(path, "seal_upload_object", after=True) as pending:
            bindings = self.gateway.bindings
            self.gateway.bindings = []
            self.assertEqual(self.request("POST", path).status_code, 403)
            self.assertEqual(self.sink.upload_state(state), "revoked")
            self.gateway.bindings = bindings
        response = pending.result()
        self.assertEqual(response.status_code, 403, response.text)
        self.restart()
        self.assertEqual(self.request("POST", path).status_code, 403)
        self.assertEqual(self.sink.upload_state(state), "revoked")
        self.assertIsNone(self.manifest(session_id))
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

    def test_terminal_decision_wins_conditional_commit_race(self):
        for terminal, status in (("revoked", 403), ("expired", 422), ("quarantined", 422)):
            with self.subTest(terminal=terminal):
                raw = records("r1")
                payload = declaration(raw)
                payload["idempotency_key"] = terminal
                session = self.start(raw, payload=payload)
                self.uploaded(session, raw)
                session_id = session.json()["session_id"]
                state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
                path = BASE + f"/upload-sessions/{session_id}/finalize"
                with self.paused_finalize(path, "_put", matches=lambda sink, key, data, **condition:
                                          "/states/" in key and data["state"] == "admitted") as pending:
                    self.sink.set_upload_state(state, terminal)
                response = pending.result()
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(self.sink.upload_state(state), terminal)
                self.assertIsNone(self.manifest(session_id))
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

    def test_overlapping_finalize_recovers_receipt_after_staging_cleanup(self):
        raw = records("r1")
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        with self.paused_finalize(path, "read_upload_object") as pending:
            winner = self.request("POST", path)
            self.assertEqual(winner.status_code, 201, winner.text)
            self.assertEqual(list(Path(self.directory.name).rglob("staging/*/[0-9]*")), [])
        replay = pending.result()
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), winner.json())
        self.assertEqual(self.manifest(session_id)[0]["receipt"], winner.json())
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 1)
        self.assertEqual(self.sink.list_quarantine(TENANT, PROJECT), [])

    def test_overlapping_replay_rechecks_committed_source_authority(self):
        other_source = "example.other"
        self.gateway.bindings.append({"status": "healthy", "selection": {"connection_ref": {"id": other_source}}})
        raw = json.dumps({**json.loads(records("r1")),
                          "references": [json.loads(records("r2", source=other_source))]}).encode() + b"\n"
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        with self.paused_finalize(path, "read_upload_object") as pending:
            self.assertEqual(self.request("POST", path).status_code, 201)
            self.gateway.bindings.pop()
        self.assertEqual(pending.result().status_code, 403)
        self.assertIsNotNone(self.manifest(session_id))
        self.assertEqual(self.sink.list_quarantine(TENANT, PROJECT), [])

    def test_restart_recovers_atomic_commit_before_manifest_publication(self):
        raw = records("r1")
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        original = S3Admission._put

        def lose_manifest_write(sink, key, data, **condition):
            if "/manifests/" in key:
                raise RuntimeError("worker stopped before manifest publication")
            return original(sink, key, data, **condition)

        with patch.object(S3Admission, "_put", lose_manifest_write):
            self.assertEqual(self.request("POST", path).status_code, 500)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])
        state_file, = Path(self.directory.name).rglob("states/*.json")
        durable = json.loads(state_file.read_bytes())
        self.assertEqual(durable["state"], "admitted")
        self.assertEqual(durable["manifest"]["record_count"], 1)
        self.assertEqual(self.storage.get_object(Bucket="example-bucket",
                         Key=durable["manifest"]["objects"][0]["key"])["Body"].read(), raw)
        self.gateway.bindings = []
        self.assertEqual(self.request("POST", path).status_code, 403)
        for terminal in ("revoked", "expired", "quarantined"):
            self.sink.set_upload_state(state, terminal)
            self.assertEqual(json.loads(state_file.read_bytes()), durable)
        self.gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": SOURCE}}}]
        self.restart()
        os.environ["INSIGHTS_ADMISSION_ENABLED"] = "false"
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).json(), durable["manifest"]["receipt"])
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), durable["manifest"]["receipt"])
        manifest_file, = Path(self.directory.name).rglob("manifests/*.json")
        self.assertEqual(json.loads(manifest_file.read_bytes()), durable["manifest"])
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_restart_preserves_legacy_committed_manifest(self):
        raw = records("r1")
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        committed = self.request("POST", path)
        self.assertEqual(committed.status_code, 201)
        state_file, = Path(self.directory.name).rglob("states/*.json")
        state_file.write_text(json.dumps({"state": "validating"}))
        self.restart()
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), committed.json())

    def test_case_01(self):
        first, second = records("r1", "r2"), records("r3")
        session = self.start(first, second)
        self.assertEqual(session.status_code, 201, session.text)
        self.assertEqual(len(session.json()["destinations"]), 2)
        self.assertNotIn("bucket", session.text)
        self.uploaded(session, first, second)
        session_id = session.json()["session_id"]
        finalize = BASE + f"/upload-sessions/{session_id}/finalize"
        initial = self.request("POST", finalize)
        self.assertEqual(initial.status_code, 201, initial.text)
        self.assertEqual(self.request("POST", finalize).status_code, 200)
        self.assertEqual(self.request("POST", finalize).json(), initial.json())
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).json(), initial.json())
        manifest = self.manifest(session_id)[0]
        self.assertEqual(manifest["record_count"], 3)
        self.assertEqual([item["sha256"] for item in manifest["objects"]],
                         [hashlib.sha256(raw).hexdigest() for raw in (first, second)])
        self.assertEqual([self.storage.get_object(Bucket="example-bucket", Key=item["key"])["Body"].read()
                          for item in manifest["objects"]], [first, second])
        self.assertEqual(self.sink.upload_state(self.sink.upload_session(TENANT, PROJECT, session_id)[0]), "admitted")
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_trace_report_objects(self):
        report = b'<testsuite tests="2" failures="1"><testcase name="retry"/><testcase name="failed"><failure/></testcase></testsuite>'
        report_hash = hashlib.sha256(report).hexdigest()
        artifact = {"format": "junit", "artifact_id": "run-1/job-1/junit",
                    "version_id": "attempt-1", "sha256": report_hash}
        trace = json.dumps({"tenant_id": TENANT, "project_id": PROJECT,
                            "source_connection_id": SOURCE, "record_id": "run-1",
                            "report": {key: artifact[key] for key in ("artifact_id", "version_id", "sha256")},
                            "selection": ["retry", "unrun"], "results": ["failed", "passed"],
                            "coverage": {"covered": 8, "total": 10}}).encode() + b"\n"
        payload = report_declaration(trace, report)
        session = self.start(trace, report, payload=payload)
        self.assertEqual(session.status_code, 201, session.text)
        self.assertEqual(len(session.json()["destinations"]), 2)
        self.assertNotIn("bucket", session.text)
        self.uploaded(session, trace, report)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        first = self.request("POST", path)
        self.assertEqual(first.status_code, 201, first.text)
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        manifest = self.manifest(session_id)[0]
        self.assertEqual(manifest["record_count"], 1)
        self.assertEqual(manifest["objects"][1]["report"], artifact)
        self.assertEqual(manifest["objects"][1]["sha256"], report_hash)
        self.assertEqual([self.storage.get_object(Bucket="example-bucket", Key=item["key"])["Body"].read()
                          for item in manifest["objects"]], [trace, report])
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).json(), first.json())
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_trace_coverage_json_report_objects(self):
        report = b'{"totals":{"covered_lines":8,"num_statements":10}}'
        artifact = {"artifact_id": "run-1/job-1/coverage", "version_id": "attempt-1",
                    "sha256": hashlib.sha256(report).hexdigest()}
        trace = json.dumps({"tenant_id": TENANT, "project_id": PROJECT,
                            "source_connection_id": SOURCE, "record_id": "coverage-1",
                            "report": artifact}).encode() + b"\n"
        payload = report_declaration(trace, report)
        payload["objects"][1].update(name="coverage.json", media_type="application/json")
        payload["objects"][1]["report"]["format"] = "coverage.py"
        payload["objects"][1]["report"]["artifact_id"] = artifact["artifact_id"]
        session = self.start(trace, report, payload=payload)
        self.assertEqual(session.status_code, 201, session.text)
        self.uploaded(session, trace, report)
        response = self.request("POST", BASE + "/upload-sessions/" +
                                session.json()["session_id"] + "/finalize")
        self.assertEqual(response.status_code, 201, response.text)
        stored = self.manifest(session.json()["session_id"])[0]["objects"][1]
        self.assertEqual(stored["report"]["format"], "coverage.py")
        self.assertEqual(self.storage.get_object(Bucket="example-bucket", Key=stored["key"])["Body"].read(), report)

    def test_report_descriptors_match_shared_schema(self):
        schema = json.loads((ROOT / "schemas/report-evidence-v1.json").read_text())
        validator = Draft202012Validator(schema)
        report = b"<testsuite/>"
        trace = trace_with_report(report)
        for format_name, media_type in upload_sessions.REPORT_MEDIA_TYPES.items():
            with self.subTest(format=format_name):
                payload = report_declaration(trace, report)
                payload["objects"][1]["report"]["format"] = format_name
                payload["objects"][1]["media_type"] = media_type
                payload["idempotency_key"] = f"format-{format_name}"
                self.assertTrue(validator.is_valid(payload["objects"][1]["report"]))
                self.assertEqual(self.start(trace, report, payload=payload).status_code, 201)
        self.assertEqual(set(schema["properties"]["format"]["enum"]),
                         set(upload_sessions.REPORT_MEDIA_TYPES))
        for invalid in ({"format": "unknown"}, {"sha256": "0"}, {"bucket": "hostile"},
                        {"artifact_id": ""}):
            payload = report_declaration(trace, report)
            payload["objects"][1]["report"].update(invalid)
            self.assertFalse(validator.is_valid(payload["objects"][1]["report"]))
            self.assertEqual(self.start(trace, report, payload=payload).status_code, 422)

    def test_trace_report_restart_before_and_after_manifest_commit(self):
        report = b"<testsuite/>"
        trace = trace_with_report(report)
        session = self.start(trace, report, payload=report_declaration(trace, report))
        self.uploaded(session, trace, report)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        with patch.object(S3Admission, "commit_upload", side_effect=RuntimeError("before commit")):
            self.assertEqual(self.request("POST", path).status_code, 500)
        self.assertIsNone(self.manifest(session_id))
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).status_code, 404)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])
        state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
        self.assertEqual(self.sink.read_upload_object(state, 1), report)
        self.restart()

        original = S3Admission._put

        def lose_manifest_write(sink, key, data, **condition):
            if "/manifests/" in key:
                raise RuntimeError("response lost after durable commit")
            return original(sink, key, data, **condition)

        with patch.object(S3Admission, "_put", lose_manifest_write):
            self.assertEqual(self.request("POST", path).status_code, 500)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])
        state_file, = Path(self.directory.name).rglob("states/*.json")
        durable = json.loads(state_file.read_bytes())
        self.assertEqual(durable["state"], "admitted")
        self.assertEqual(durable["manifest"]["objects"][1]["report"]["sha256"],
                         hashlib.sha256(report).hexdigest())
        self.assertEqual([self.storage.get_object(Bucket="example-bucket", Key=item["key"])["Body"].read()
                          for item in durable["manifest"]["objects"]], [trace, report])
        self.restart()
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), durable["manifest"]["receipt"])
        manifest_file, = Path(self.directory.name).rglob("manifests/*.json")
        self.assertEqual(json.loads(manifest_file.read_bytes()), durable["manifest"])
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_trace_report_disabled_admission_retains_committed_copy(self):
        report = b"<testsuite/>"
        trace = trace_with_report(report)
        session = self.start(trace, report, payload=report_declaration(trace, report))
        self.uploaded(session, trace, report)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        first = self.request("POST", path)
        self.assertEqual(first.status_code, 201, first.text)
        os.environ["INSIGHTS_ADMISSION_ENABLED"] = "false"
        self.restart()
        self.assertEqual(self.start(trace, report).status_code, 403)
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).json(), first.json())
        manifest = self.manifest(session_id)[0]
        self.assertEqual(self.storage.get_object(Bucket="example-bucket", Key=manifest["objects"][1]["key"])
                         ["Body"].read(), report)
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 1)
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_trace_report_revocation_during_seal_never_publishes(self):
        report = b"<testsuite/>"
        trace = trace_with_report(report)
        session = self.start(trace, report, payload=report_declaration(trace, report))
        self.uploaded(session, trace, report)
        original = S3Admission.seal_upload_object

        def revoke_after_report(sink, state, index, data):
            key = original(sink, state, index, data)
            if index == 1:
                self.gateway.bindings = []
            return key

        path = BASE + "/upload-sessions/" + session.json()["session_id"] + "/finalize"
        with patch.object(S3Admission, "seal_upload_object", revoke_after_report):
            self.assertEqual(self.request("POST", path).status_code, 403)
        self.gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": SOURCE}}}]
        self.assertEqual(self.request("POST", path).status_code, 403)
        self.assertIsNone(self.manifest(session.json()["session_id"]))
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

    def test_trace_report_denies_foreign_and_revoked_scope(self):
        report = b"<testsuite/>"
        foreign = records("r1", project=OTHER_PROJECT)
        session = self.start(foreign, report, payload=report_declaration(foreign, report))
        self.assertEqual(session.status_code, 201, session.text)
        self.uploaded(session, foreign, report)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        self.assertEqual(self.request("POST", path).status_code, 403)
        self.assertIsNone(self.manifest(session_id))
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).status_code, 404)
        self.assertEqual(list(Path(self.directory.name).rglob("objects/*/*")), [])

        trace = records("r1")
        payload = report_declaration(trace, report)
        payload["idempotency_key"] = "revoked-report"
        session = self.start(trace, report, payload=payload)
        self.uploaded(session, trace, report)
        self.gateway.bindings = []
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 403)
        self.assertIsNone(self.manifest(session_id))
        self.assertEqual(list(Path(self.directory.name).rglob("objects/*/*")), [])

    def test_trace_report_rejects_invalid_and_mismatched_bytes(self):
        trace, report = records("r1"), b"<testsuite/>"
        for changed in (lambda item: item.update(name="../foreign.xml"),
                        lambda item: item.update(size=16 * 1024 * 1024 + 1),
                        lambda item: item.update(media_type="application/x-ndjson"),
                        lambda item: item.update(record_count=1),
                        lambda item: item["report"].update(sha256="0" * 64),
                        lambda item: item["report"].update(bucket="hostile")):
            with self.subTest(change=changed):
                payload = report_declaration(trace, report)
                changed(payload["objects"][1])
                self.assertEqual(self.start(trace, report, payload=payload).status_code, 422)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])

        payload = report_declaration(trace, report)
        payload["idempotency_key"] = "expired-report"
        session = self.start(trace, report, payload=payload)
        self.uploaded(session, trace, report)
        with patch.object(upload_sessions, "datetime", wraps=datetime) as frozen:
            frozen.now.return_value = datetime.now(UTC) + timedelta(minutes=16)
            self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                          session.json()["session_id"] + "/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session.json()["session_id"]))

        payload["idempotency_key"] = "mismatched-report"
        session = self.start(trace, report, payload=payload)
        self.assertEqual(session.status_code, 201, session.text)
        self.assertEqual(self.request("PUT", session.json()["destinations"][0], content=trace).status_code, 204)
        different = b"<bad-suite/>"
        self.assertEqual(len(different), len(report))
        self.assertEqual(self.request("PUT", session.json()["destinations"][1], content=different).status_code, 204)
        self.assertEqual(self.request("PUT", session.json()["destinations"][1], content=report).status_code, 409)
        self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                      session.json()["session_id"] + "/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session.json()["session_id"]))

        payload = report_declaration(trace, report)
        payload["idempotency_key"] = "unreferenced-report"
        session = self.start(trace, report, payload=payload)
        self.uploaded(session, trace, report)
        self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                      session.json()["session_id"] + "/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session.json()["session_id"]))
        self.assertEqual(list(Path(self.directory.name).rglob("objects/*/*")), [])
        receipt = self.sink.list_quarantine(TENANT, PROJECT)
        self.assertCountEqual([item["reason"] for item in receipt],
                              ["digest_or_size_mismatch", "unreferenced_report"])
        self.assertNotIn("bad-suite", json.dumps(receipt))

        forged = json.dumps({"tenant_id": TENANT, "project_id": PROJECT,
                             "source_connection_id": SOURCE, "record_id": "r1",
                             "report": {"artifact_id": "run-1/job-1/junit", "version_id": "attempt-1",
                                        "sha256": "0" * 64}}).encode() + b"\n"
        forged_payload = report_declaration(forged, report)
        forged_payload["idempotency_key"] = "forged-report-reference"
        session = self.start(forged, report, payload=forged_payload)
        self.uploaded(session, forged, report)
        self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                      session.json()["session_id"] + "/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session.json()["session_id"]))
        self.assertCountEqual([item["reason"] for item in self.sink.list_quarantine(TENANT, PROJECT)],
                              ["digest_or_size_mismatch", "unreferenced_report", "invalid_report_reference"])

        malformed = json.dumps({"tenant_id": TENANT, "project_id": PROJECT,
                                "source_connection_id": SOURCE, "record_id": "r2",
                                "report": {"artifact_id": ["run-1/job-1/junit"],
                                           "version_id": "attempt-1", "sha256": "0" * 64}}).encode() + b"\n"
        payload = report_declaration(malformed, report)
        payload["idempotency_key"] = "malformed-report-reference"
        session = self.start(malformed, report, payload=payload)
        self.uploaded(session, malformed, report)
        self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                      session.json()["session_id"] + "/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session.json()["session_id"]))

    def test_case_02(self):
        raw = records("r1")
        invalid = declaration(raw)
        invalid["bucket"] = "foreign-destination"
        self.assertEqual(self.start(raw, payload=invalid).status_code, 422)
        invalid = declaration(raw)
        invalid["objects"][0]["name"] = "../foreign.jsonl"
        self.assertEqual(self.start(raw, payload=invalid).status_code, 422)
        self.assertEqual(self.request("POST", "/engineering-insights/v2/projects/no-access/upload-sessions",
                                      json_body=declaration(raw)).status_code, 403)
        other = records("r1", project=OTHER_PROJECT)
        other_request = declaration(other)
        other_session = self.request("POST", OTHER_BASE + "/upload-sessions", json_body=other_request)
        self.assertEqual(other_session.status_code, 201, other_session.text)
        baseline = declaration(raw)
        baseline["idempotency_key"] = "isolated-a"
        self.assertNotEqual(self.start(raw, payload=baseline).json()["session_id"], other_session.json()["session_id"])
        self.assertEqual(self.request("PUT", other_session.json()["destinations"][0], content=other).status_code, 204)
        self.assertEqual(self.request("POST", OTHER_BASE + "/upload-sessions/" +
                                      other_session.json()["session_id"] + "/finalize").status_code, 201)
        self.assertIsNotNone(self.sink.upload_manifest(TENANT, OTHER_PROJECT, other_session.json()["session_id"]))
        foreign = raw.rstrip()[:-1] + b',"source_ref":{"tenant_id":"' + TENANT.encode() + \
            b'","project_id":"' + OTHER_PROJECT.encode() + b'","source_connection_id":"' + SOURCE.encode() + \
            b'","record_id":"r1","record_type":"run","record_revision":"1"}}\n'
        cross = declaration(foreign)
        cross["idempotency_key"] = "foreign-nested"
        session = self.start(foreign, payload=cross)
        self.uploaded(session, foreign)
        self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                      session.json()["session_id"] + "/finalize").status_code, 403)
        self.assertIsNone(self.manifest(session.json()["session_id"]))
        self.assertEqual(self.request("GET", BASE + "/admissions/" + other_session.json()["session_id"]).status_code, 403)
        bad = declaration(raw)
        bad["objects"][0]["sha256"] = "0" * 64
        session = self.start(raw, payload=bad)
        self.uploaded(session, raw)
        self.assertEqual(self.start(raw).status_code, 409)
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session_id))
        reasons = self.request("GET", BASE + f"/quarantine?product_id={PRODUCT}&source_connection_id={SOURCE}")
        self.assertEqual(reasons.status_code, 200, reasons.text)
        self.assertEqual([entry["reason"] for entry in reasons.json()], ["digest_or_size_mismatch"])
        self.assertNotIn("r1", reasons.text)
        later = declaration(raw)
        later["idempotency_key"] = "expired"
        session = self.start(raw, payload=later)
        with patch.object(upload_sessions, "datetime", wraps=datetime) as frozen:
            frozen.now.return_value = datetime.now(UTC) + timedelta(minutes=16)
            self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session.json()['session_id']}/finalize").status_code, 422)
        revoked = declaration(raw)
        revoked["idempotency_key"] = "revoked"
        session = self.start(raw, payload=revoked)
        self.uploaded(session, raw)
        self.gateway.bindings = []
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session.json()['session_id']}/finalize").status_code, 403)
        self.assertIsNone(self.manifest(session.json()["session_id"]))
        self.assertEqual(self.sink.upload_state(self.sink.upload_session(TENANT, PROJECT,
                         session.json()["session_id"])[0]), "revoked")
        self.gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": SOURCE}}}]
        barrier = declaration(raw)
        barrier["idempotency_key"] = "revoked-before-commit"
        session = self.start(raw, payload=barrier)
        self.uploaded(session, raw)
        original = S3Admission.seal_upload_object

        def revoke_after_sealing(sink, state, index, data):
            key = original(sink, state, index, data)
            self.gateway.bindings = []
            return key

        with patch.object(S3Admission, "seal_upload_object", revoke_after_sealing):
            self.assertEqual(self.request("POST", BASE + "/upload-sessions/" +
                                          session.json()["session_id"] + "/finalize").status_code, 403)
        self.assertIsNone(self.manifest(session.json()["session_id"]))

    def test_case_03(self):
        raw = records("r1")
        session = self.start(raw)
        self.uploaded(session, raw)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        with patch.object(S3Admission, "commit_upload", side_effect=RuntimeError("before commit")):
            self.assertEqual(self.request("POST", path).status_code, 500)
        self.assertIsNone(self.manifest(session_id))
        state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
        self.assertEqual(self.sink.upload_state(state), "validating")
        self.assertEqual(state["source_revision"], "source-fixed-1")
        self.assertEqual(state["policy_revision"], "policy-fixed-1")
        self.assertEqual(self.sink.read_upload_object(state, 0), raw)
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).status_code, 404)
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])
        self.restart()
        original = S3Admission.commit_upload

        def committed_then_lost(sink, session, manifest):
            original(sink, session, manifest)
            raise RuntimeError("response lost after commit")

        with patch.object(S3Admission, "commit_upload", committed_then_lost):
            self.assertEqual(self.request("POST", path).status_code, 500)
        committed = self.manifest(session_id)[0]
        self.assertEqual(committed["record_count"], 1)
        self.assertEqual(committed["source_revision"], "source-fixed-1")
        self.assertEqual(committed["policy_revision"], "policy-fixed-1")
        self.assertEqual(self.storage.get_object(Bucket="example-bucket", Key=committed["objects"][0]["key"])
                         ["Body"].read(), raw)
        self.assertEqual(self.sink.upload_state(state), "admitted")
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 1)
        self.restart()
        self.assertEqual(self.request("POST", path).status_code, 200)
        self.assertEqual(self.sink.upload_state(self.sink.upload_session(TENANT, PROJECT, session_id)[0]), "admitted")
        receipt = self.request("GET", BASE + "/admissions/" + session_id)
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt.json(), committed["receipt"])
        os.environ["INSIGHTS_ADMISSION_ENABLED"] = "false"
        self.assertEqual(self.start(raw).status_code, 403)
        self.assertEqual(self.request("POST", path).json(), committed["receipt"])
        self.assertEqual(self.request("GET", BASE + "/admissions/" + session_id).json(), committed["receipt"])
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 1)
        self.assertEqual(list(Path(self.directory.name).rglob("staging/*/*")), [])

    def test_case_03_usage_cursor(self):
        usage_line = {**line("event-1", 1, "metered", "2.50", project=PROJECT), "tenant_id": TENANT}
        first = {**page([usage_line], project=PROJECT, complete=False, next_cursor="cursor-1"),
                 "tenant_id": TENANT}
        second = {**page([], project=PROJECT), "tenant_id": TENANT}
        source = Mock()
        source.page.return_value = first
        authorize = Mock(return_value=True)
        sink = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        args = {"tenant_id": TENANT, "product_id": PRODUCT, "project_id": PROJECT,
                "publisher_id": "example-publisher"}
        with patch.object(sink, "advance", side_effect=RuntimeError("lost before cursor commit")):
            with self.assertRaisesRegex(RuntimeError, "lost before cursor"):
                UsageAdapter(source, authorize, sink).ingest_page(**args)
        self.assertEqual(sink.checkpoint(), (None, None))
        fact_files = list(Path(self.directory.name).rglob("usage/project/product=*/facts/*.json"))
        self.assertEqual(len(fact_files), 1)
        original_bytes = fact_files[0].read_bytes()
        self.assertEqual(json.loads(original_bytes), {"source_revision": first["source_revision"],
                                                      "policy_revision": first["policy_revision"],
                                                      "line": usage_line})
        self.restart()
        restarted = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        self.assertEqual(UsageAdapter(source, authorize, restarted).ingest_page(**args)["items"], [usage_line])
        committed_cursor, committed_etag = restarted.checkpoint()
        self.assertEqual(committed_cursor, "cursor-1")
        self.assertEqual(json.loads(self.storage.get_object(Bucket="example-bucket", Key=restarted.prefix + "cursor.json")
                                    ["Body"].read()), {"cursor": "cursor-1"})
        self.assertFalse(restarted.advance("stale-advance", '"stale-etag"'))
        self.assertEqual(restarted.checkpoint(), (committed_cursor, committed_etag))
        self.assertEqual(S3UsageSink(self.sink, TENANT, OTHER_PROJECT, PRODUCT).checkpoint(), (None, None))
        self.assertEqual(S3UsageSink(self.sink, TENANT, PROJECT, "other-product").checkpoint(), (None, None))
        self.assertEqual(fact_files[0].read_bytes(), original_bytes)
        self.assertEqual(len(list(Path(self.directory.name).rglob("usage/project/product=*/facts/*.json"))), 1)
        with self.assertRaises(UsageAdmissionError):
            UsageAdapter(source, authorize, restarted).ingest_page(**args, cursor="stale")
        source.page.return_value = second
        self.restart()
        resumed = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        self.assertEqual(UsageAdapter(source, authorize, resumed).ingest_page(**args)["items"], [])
        self.assertEqual(source.page.call_args.kwargs["cursor"], "cursor-1")

    def test_case_03_usage_denial_before_cursor(self):
        usage_line = {**line("event-2", 2, "estimated", "3.00", project=PROJECT), "tenant_id": TENANT}
        source = Mock()
        source.page.return_value = {**page([usage_line], project=PROJECT, complete=False, next_cursor="cursor-2"),
                                    "tenant_id": TENANT}
        authorize = Mock(side_effect=[True, True, False])
        sink = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        args = {"tenant_id": TENANT, "product_id": PRODUCT, "project_id": PROJECT,
                "publisher_id": "example-publisher"}
        with self.assertRaises(UsageAdmissionError):
            UsageAdapter(source, authorize, sink).ingest_page(**args)
        self.assertEqual(sink.checkpoint(), (None, None))
        self.assertEqual(len(list(Path(self.directory.name).rglob("usage/project/product=*/facts/*.json"))), 1)
        self.restart()
        authorize.return_value = True
        authorize.side_effect = None
        resumed = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        self.assertEqual(UsageAdapter(source, authorize, resumed).ingest_page(**args)["items"], [usage_line])
        self.assertEqual(resumed.checkpoint()[0], "cursor-2")
        self.assertEqual(len(list(Path(self.directory.name).rglob("usage/project/product=*/facts/*.json"))), 1)

    def test_case_03_usage_cursor_response_loss(self):
        usage_line = {**line("event-3", 3, "settled", "1.75", project=PROJECT), "tenant_id": TENANT}
        source = Mock()
        first = {**page([usage_line], project=PROJECT, complete=False, next_cursor="cursor-3"),
                 "tenant_id": TENANT}
        second = {**page([], project=PROJECT), "tenant_id": TENANT}
        source.page.return_value = first
        sink = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        original = sink.advance

        def committed_then_lost(cursor, previous):
            original(cursor, previous)
            raise RuntimeError("response lost after cursor")

        args = {"tenant_id": TENANT, "product_id": PRODUCT, "project_id": PROJECT,
                "publisher_id": "example-publisher"}
        with patch.object(sink, "advance", committed_then_lost):
            with self.assertRaisesRegex(RuntimeError, "response lost after cursor"):
                UsageAdapter(source, lambda *values: True, sink).ingest_page(**args)
        self.assertEqual(sink.checkpoint()[0], "cursor-3")
        self.restart()
        source.page.return_value = second
        resumed = S3UsageSink(self.sink, TENANT, PROJECT, PRODUCT)
        self.assertEqual(UsageAdapter(source, lambda *values: True, resumed).ingest_page(**args)["items"], [])
        self.assertEqual(source.page.call_args.kwargs["cursor"], "cursor-3")
        self.assertEqual(len(list(Path(self.directory.name).rglob("usage/project/product=*/facts/*.json"))), 1)

    def test_case_03_tenant_reconciliation_scope(self):
        usage_line = line("tenant-event", 3, "metered", "0", project=None)
        usage_line["tenant_id"] = TENANT
        source = Mock()
        source.page.return_value = {**page([usage_line], project=None), "tenant_id": TENANT}
        sink = S3UsageSink(self.sink, TENANT, None, None, source_stream="tenant-reconciliation")
        args = {"tenant_id": TENANT, "product_id": None, "project_id": None,
                "publisher_id": "example-publisher", "source_stream": "tenant-reconciliation"}
        self.assertEqual(UsageAdapter(source, lambda *values: True, sink).ingest_page(**args)["items"], [usage_line])
        self.assertEqual(len(list(Path(self.directory.name).rglob("tenant-reconciliation/usage/**/facts/*.json"))), 1)
        self.assertEqual(len(list(Path(self.directory.name).rglob("project=*/usage/**/facts/*.json"))), 0)


if __name__ == "__main__":
    unittest.main()
