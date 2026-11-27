"""Run the maintained CLI from only the assets shipped in the issue-worker image."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer


ROOT = Path(__file__).resolve().parents[4]
WORKER = ROOT / "modules/agent-factory/agent-worker-image"
WORKSPACE = "00000000-0000-4000-8000-000000000001"
DEPLOYMENT = "00000000-0000-4000-8000-000000000002"


class SuperplaneCliPackagingTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.stage = self.root / "opt/adp"
        self.stage.mkdir(parents=True)
        dockerfile = (WORKER / "Dockerfile").read_text()
        copied = re.findall(r"^COPY (modules/gateway/cli/[^\n]+) /opt/adp/$", dockerfile, re.M)
        self.assertEqual(len(copied), 1)
        for name in copied[0].split():
            shutil.copyfile(ROOT / name, self.stage / Path(name).name)
        (self.stage / "adp").chmod(0o755)
        self.binary = self.root / "adp"
        self.binary.symlink_to(self.stage / "adp")
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root / "empty-home"),
            "ADP_AGENT_AUTHORITY_ENABLED": "true",
            # A real worker has this value; it must not trigger human resolution.
            "ADP_TENANT_ID": "original-issue-tenant",
            "SIGV4_PROXY_TARGET": "https://gateway.example.test/dev",
        }

    def run_cli(self, *args):
        return subprocess.run(
            [str(self.binary), *args],
            env=self.env,
            cwd=self.root,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_execution_and_preview_help_from_shipped_assets(self):
        for action, options in [
            ("execution", ["--workspace", "--id", "--action", "launch", "down"]),
            ("preview", ["--execution-mode", "issue-agent", "--workload-kind"]),
            ("profiles", ["--workspace", "--workload-kind", "serving", "batch"]),
        ]:
            result = self.run_cli("superplane", "deploy", action, "--help")
            self.assertEqual(result.returncode, 0, result.stderr)
            for option in options:
                self.assertIn(option, result.stdout)
            self.assertEqual(result.stderr, "")

    def test_execution_reaches_original_issue_proxy_without_laptop_helpers(self):
        paths = []

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                data = json.dumps({"status": "Pending", "deployment_id": DEPLOYMENT}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Proxy)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env["SIGV4_PROXY_PORT"] = str(server.server_port)
        credential = self.root / "run.jwt"
        claims = (
            base64.urlsafe_b64encode(json.dumps({"invocation_id": "original-run"}).encode())
            .decode()
            .rstrip("=")
        )
        credential.write_text(f"e30.{claims}.fixture")
        credential.chmod(0o600)
        self.env["ADP_RUN_CREDENTIAL_FILE"] = str(credential)
        result = self.run_cli(
            "superplane",
            "deploy",
            "execution",
            "--workspace",
            WORKSPACE,
            "--id",
            DEPLOYMENT,
            "--json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            paths, [f"/superplane/v1/workspaces/{WORKSPACE}/deployments/{DEPLOYMENT}/execution"]
        )
        self.assertIn(DEPLOYMENT, result.stdout)
        self.assertNotIn("deployment is configured", result.stderr)

    def test_missing_issue_proof_refuses_without_human_fallback(self):
        result = self.run_cli(
            "superplane",
            "deploy",
            "execution",
            "--workspace",
            WORKSPACE,
            "--id",
            DEPLOYMENT,
            "--json",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no human login fallback", result.stdout + result.stderr)
        self.assertNotIn("Deployment helper not found", result.stderr)

    def test_explicit_identity_override_refused(self):
        for option in ["--deployment", "--tenant"]:
            result = self.run_cli(option, "foreign", "superplane", "deploy", "execution", "--help")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("original run binding", result.stderr)


    def test_profiles_from_shipped_wrapper_reach_only_selected_catalog(self):
        paths = []
        value = {"workspace_id": WORKSPACE, "target": {"cluster_name": "registered-fixture", "region": "us-east-1"}, "profiles": [{"profile_id": "regional-gpu", "regions": ["eu-west-1"], "execution_mode": "issue-agent"}], "can_submit": True, "capacity_verified": False}

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append((self.path, self.headers.get("Authorization")))
                data = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Proxy)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env["SIGV4_PROXY_PORT"] = str(server.server_port)
        credential = self.root / "run.jwt"
        claims = base64.urlsafe_b64encode(b'{"invocation_id":"original-run"}').decode().rstrip("=")
        credential.write_text("header." + claims + ".signature")
        self.env["ADP_RUN_CREDENTIAL_FILE"] = str(credential)
        for kind, collection in [(None, "deployment-profiles"), ("serving", "deployment-profiles"), ("batch", "batch-profiles")]:
            arguments = ["superplane", "deploy", "profiles", "--workspace", WORKSPACE, "--json"]
            if kind is not None:
                arguments += ["--workload-kind", kind]
            result = self.run_cli(*arguments)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout)["detail"], value)
            self.assertEqual(paths[-1], (f"/superplane/v1/workspaces/{WORKSPACE}/{collection}", None))
        invalid = self.run_cli("superplane", "deploy", "profiles", "--workspace", WORKSPACE, "--workload-kind", "other")
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(len(paths), 3)


if __name__ == "__main__":
    unittest.main()
