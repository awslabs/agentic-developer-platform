import copy
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"


class ClosureAuthorityTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import authority_job
        import authority_readback

        self.job = authority_job
        self.reader = authority_readback
        self.pins = {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                     "dispatch_revision": "c" * 40, "run_id": "321", "run_attempt": "2"}
        self.config = {
            "gateway_url": "https://gateway.example.invalid/api/orchestration/operations-release-job/target",
            "allowed_hosts": ["gateway.example.invalid"], "oidc_hosts": ["oidc.example.invalid"],
            "role_arn": "arn:aws:iam::000000000000:role/observer",
            "mutation_role_arn": "arn:aws:iam::000000000000:role/finalizer",
            "target": {"connection_id": "owned", "resource_kind": "fixture", "resource_id": "fixture-one",
                       "account_id": "000000000000", "region": "us-east-1"},
            "source_revision": self.pins["source_revision"],
            "definition_revision": self.pins["definition_revision"],
            "correlation": "orch:00000000-0000-4000-8000-000000000001", "contract_digest": "d" * 64,
        }
        self.context = {
            "GITHUB_SHA": self.pins["dispatch_revision"], "GITHUB_WORKFLOW_SHA": self.pins["dispatch_revision"],
            "GITHUB_RUN_ID": self.pins["run_id"], "GITHUB_RUN_ATTEMPT": self.pins["run_attempt"],
            "GITHUB_REPOSITORY": "aws-e/adp",
            "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/insights-poc-finalize.yml@refs/heads/main",
            "ADP_CORRELATION": self.config["correlation"], "ADP_CONTRACT_DIGEST": self.config["contract_digest"],
            "ADP_SOURCE_REVISION": self.pins["source_revision"],
            "ADP_DEFINITION_REVISION": self.pins["definition_revision"],
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "private-request-token",
        }
        self.run = {"id": 321, "run_attempt": 2, "head_sha": self.pins["dispatch_revision"],
                    "event": "workflow_dispatch", "conclusion": None,
                    "path": ".github/workflows/insights-poc-finalize.yml@refs/heads/main",
                    "display_title": "ADP deployment " + self.config["correlation"]}
        self.jobs = {"total_count": 2, "jobs": [
            {"name": "closure-authority", "run_id": 321, "conclusion": "success", "runner_name": "protected"},
            {"name": "closure-receipt", "run_id": 321, "conclusion": None, "runner_name": "protected"},
        ]}
        self.artifacts = {"total_count": 1, "artifacts": [
            {"id": 99, "name": "devlake-closure-authority-321-2", "expired": False,
             "workflow_run": {"id": 321, "head_sha": self.pins["dispatch_revision"]}},
        ]}
        self.requests = []

    def authorize(self, url, headers, body=None):
        self.requests.append((url, headers, body))
        if body is None:
            return {"value": "private-oidc-assertion"}
        payload = json.loads(body)
        self.assertEqual(payload["workflow"], "insights-poc-finalize.yml")
        return {"authorized": True, "target": self.config["target"],
                "source_revision": self.pins["source_revision"],
                "contract_digest": self.config["contract_digest"],
                "run_id": self.pins["run_id"], "run_attempt": self.pins["run_attempt"]}

    def produce(self):
        proof = self.job.authorize(self.config, self.context, self.authorize, phase="closure")
        self.receipt = self.job.public_receipt(proof)
        return proof

    def transport(self, path):
        if path.endswith("/artifacts/99/zip"):
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("observation.json", json.dumps(self.receipt))
            return archive.getvalue()
        if path.endswith("/artifacts?per_page=100"):
            return json.dumps(self.artifacts).encode()
        if path.endswith("/attempts/2/jobs?per_page=100"):
            return json.dumps(self.jobs).encode()
        if path.endswith("/runs/321"):
            return json.dumps(self.run).encode()
        self.fail("unexpected provider request: " + path)

    def test_actual_authorization_to_independent_readback_without_final_verdict(self):
        proof = self.produce()
        observed = self.reader.observe(self.pins, self.config, self.transport, phase="closure")
        self.assertEqual(observed["workflow"], "insights-poc-finalize.yml")
        self.assertEqual(observed["artifact_id"], "99")
        for field, value in self.pins.items():
            self.assertEqual(observed[field], value)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[1][1]["Authorization"], "Bearer private-oidc-assertion")
        self.assertIsNone(self.run["conclusion"])
        self.assertNotIn("finalize", [job["name"] for job in self.jobs["jobs"]])
        for secret in ("private-request-token", "private-oidc-assertion", "fixture-one", "000000000000"):
            self.assertNotIn(secret, json.dumps(self.receipt))
        self.assertNotIn("private-oidc-assertion", json.dumps(proof))

    def test_closure_cannot_authorize_from_pilot_or_unknown_workflow(self):
        for workflow in ("devlake-poc-qualify.yml", "other.yml", ""):
            context = {**self.context, "GITHUB_WORKFLOW_REF":
                       "aws-e/adp/.github/workflows/" + workflow + "@refs/heads/main"}
            with self.subTest(workflow=workflow), self.assertRaises(ValueError):
                self.job.authorize(self.config, context, self.authorize, phase="closure")
        self.assertEqual(self.requests, [])

    def test_closure_refuses_denied_revoked_foreign_or_changed_authority(self):
        for changed in ({"authorized": False}, {"target": {}}, {"run_id": "123"},
                        {"run_attempt": "1"}, {"source_revision": "f" * 40},
                        {"contract_digest": "e" * 64}):
            def request(url, headers, body=None):
                result = self.authorize(url, headers, body)
                return {**result, **changed} if body else result

            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.job.authorize(self.config, self.context, request, phase="closure")

    def test_readback_rejects_pilot_stale_failed_and_foreign_provenance(self):
        self.produce()
        originals = copy.deepcopy((self.run, self.jobs, self.artifacts, self.receipt))
        for target, field, value in (
                ("run", "path", ".github/workflows/devlake-poc-qualify.yml"),
                ("run", "run_attempt", 1), ("run", "head_sha", "e" * 40),
                ("run", "conclusion", "failure"), ("run", "display_title", "ADP deployment foreign"),
                ("job", "name", "authority"), ("job", "conclusion", "failure"),
                ("job", "run_id", 123), ("job", "runner_name", ""),
                ("artifact", "name", "devlake-authority-321-2"), ("artifact", "expired", True),
                ("receipt", "response_sha256", "0" * 64), ("receipt", "request_sha256", "0" * 64)):
            self.run, self.jobs, self.artifacts, self.receipt = copy.deepcopy(originals)
            selected = {"run": self.run, "job": self.jobs["jobs"][0],
                        "artifact": self.artifacts["artifacts"][0], "receipt": self.receipt}[target]
            selected[field] = value
            with self.subTest(target=target, field=field), self.assertRaises(ValueError):
                self.reader.observe(self.pins, self.config, self.transport, phase="closure")

    def test_pilot_reader_does_not_accept_closure_receipt(self):
        self.produce()
        with self.assertRaises(ValueError):
            self.reader.observe(self.pins, self.config, self.transport)

    def test_cli_does_not_emit_a_receipt_when_closure_authority_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "private.json"
            public = Path(directory) / "observation.json"
            stderr = io.StringIO()
            with patch.dict(os.environ, self.context), patch.object(self.job, "private_json", return_value=self.config), \
                    patch.object(self.job, "authorize", side_effect=ValueError("private failure")) as authorize, \
                    redirect_stderr(stderr):
                status = self.job.main(["--phase", "closure", "--config", "/private/config.json",
                                        "--output", str(private), "--public-output", str(public)])
            self.assertEqual(status, 1)
            self.assertEqual(authorize.call_args.kwargs, {"phase": "closure"})
            self.assertFalse(private.exists())
            self.assertFalse(public.exists())
            self.assertNotIn("private failure", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
