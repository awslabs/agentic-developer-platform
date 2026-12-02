"""Exercise the installed shell entrypoint, not just its Python argument parser."""

import base64
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def installed_cli(home):
    cli = Path(os.environ.get("ADP_SUPERPLANE_CLI", "/opt/adp/adp"))
    if not cli.is_file():
        # Host CI stages exactly the files declared by the runtime image.
        # Image builds use /opt/adp directly, including its real modes.
        root = Path(__file__).resolve().parents[4]
        dockerfile = root / "modules/agent-factory/agent-worker-image/Dockerfile"
        stage = home / "cli"
        stage.mkdir()
        for line in dockerfile.read_text().splitlines():
            if not line.startswith("COPY ") or not line.endswith(" /opt/adp/"):
                continue
            words = shlex.split(line)
            if words and words[0] == "COPY" and words[-1] == "/opt/adp/":
                for relative in words[1:-1]:
                    shutil.copy2(root / relative, stage / Path(relative).name)
        cli = stage / "adp"
        cli.chmod(0o755)
    return cli


class InstalledSuperplaneCli(unittest.TestCase):
    def test_capacity_leaves_use_installed_shell_and_original_run_transport(self):
        workspace = "00000000-0000-4000-8000-000000000001"
        parent = "00000000-0000-4000-8000-000000000002"
        approval = "00000000-0000-4000-8000-000000000003"
        observed = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self):
                size = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(size)) if size else None
                observed.append((self.command, self.path, body, self.headers.get("Authorization")))
                payload = json.dumps({"capacity_request_id": parent}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = respond
            do_GET = respond

        with tempfile.TemporaryDirectory(prefix="capacity-cli-check-") as directory:
            home = Path(directory)
            cli = installed_cli(home)
            credential = home / "fixture-credential"
            claims = base64.urlsafe_b64encode(b'{"invocation_id":"fixture-run"}').decode().rstrip("=")
            credential.write_text("header." + claims + ".fixture")
            document = home / "request.json"
            document.write_text(json.dumps({"request_id": parent}))
            child = home / "child.json"
            child_request = {
                "operation_id": "00000000-0000-4000-8000-000000000004",
                "name": "fixture-child",
                "model_name": "fixture/model",
                "profile_id": "installed-profile",
                "execution_mode": "issue-agent",
                "planning": {"status": "planned-not-submitted", "task": {}, "operation": {}, "model_requirements": {}, "sizing": {}},
            }
            child.write_text(json.dumps(child_request))
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                env = {
                    "PATH": os.environ["PATH"], "HOME": directory,
                    "ADP_AGENT_AUTHORITY_ENABLED": "true",
                    "ADP_RUN_CREDENTIAL_FILE": str(credential),
                    "SIGV4_PROXY_TARGET": "https://fixture.invalid/api/agent",
                    "SIGV4_PROXY_PORT": str(server.server_port),
                }

                def invoke(*args):
                    return subprocess.run([str(cli), *args], env=env, text=True, capture_output=True, timeout=20)

                base = f"/superplane/v1/workspaces/{workspace}/capacity-requests"
                cases = [
                    ("preview", "POST", base + "/preview", []),
                    ("create", "POST", base, ["--approval-id", approval, "--plan-revision", "a" * 64]),
                    ("allocate", "POST", base + f"/{parent}/allocations", ["--id", parent]),
                    ("status", "GET", base + f"/{parent}", ["--id", parent]),
                    ("workload", "GET", base + f"/{parent}/workload", ["--id", parent]),
                    ("receipt", "POST", base + f"/{parent}/workload-receipt", ["--id", parent]),
                ]
                try:
                    for action, method, path, extra in cases:
                        with self.subTest(action=action):
                            args = ["superplane", "capacity", action, "--workspace", workspace, "--json", *extra]
                            if action == "allocate":
                                invalid = invoke(*args, "--request-file", str(document), "--yes")
                                self.assertEqual(invalid.returncode, 1)
                                self.assertEqual(json.loads(invalid.stdout)["error"]["code"], "invalid_capacity_request")
                                self.assertEqual(len(observed), 2, "parent requirements must not reach allocation transport")
                            if method == "POST":
                                args.extend(["--request-file", str(child if action == "allocate" else document), "--yes"])
                            response = invoke(*args)
                            self.assertEqual(response.returncode, 0, response.stderr + response.stdout)
                            self.assertEqual(response.stderr, "")
                            self.assertEqual(json.loads(response.stdout)["status"], "ok")
                            actual_method, actual_path, body, authorization = observed[-1]
                            self.assertEqual((actual_method, actual_path), (method, path))
                            self.assertIsNone(authorization)
                            if body is not None:
                                self.assertEqual(body["product_run_id"], "fixture-run")
                            if action == "allocate":
                                self.assertEqual(body, {**child_request, "product_run_id": "fixture-run"})
                    self.assertEqual(len(observed), 6)
                    for args in [
                        ("superplane", "capacity", "delete"),
                        ("--tenant", "foreign", "superplane", "capacity", "status"),
                        ("--deployment", "foreign", "superplane", "capacity", "status"),
                    ]:
                        self.assertEqual(invoke(*args).returncode, 2)
                    self.assertEqual(len(observed), 6)
                finally:
                    server.shutdown()
                    thread.join(timeout=2)

    def test_preview_reaches_only_its_bound_transport_and_help_is_clean(self):
        workspace = "00000000-0000-4000-8000-000000000001"
        operation = "00000000-0000-4000-8000-000000000002"
        observed = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                observed.append((self.path, body, self.headers.get("Authorization")))
                payload = json.dumps(
                    {
                        "request_id": operation,
                        "deployment_id": operation,
                        "allocation_id": "00000000-0000-4000-8000-000000000003",
                        "revision": "a" * 64,
                        "controller_plan": {},
                        "approval_request": {
                            "workspace_id": workspace,
                            "action": "provision",
                            "idempotency_key": operation,
                            "parameters": {},
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with tempfile.TemporaryDirectory(prefix="superplane-cli-check-") as directory:
            home = Path(directory)
            cli = installed_cli(home)

            credential = home / "fixture-credential"
            claims = (
                base64.urlsafe_b64encode(b'{"invocation_id":"fixture-run"}').decode().rstrip("=")
            )
            credential.write_text("header." + claims + ".fixture")
            handoff = home / "handoff.json"
            handoff.write_text(
                json.dumps({"status": "planned-not-submitted", "task": {}, "operation": {}})
            )
            options = home / "batch.json"
            options.write_text(
                json.dumps(
                    {
                        "image": "fixture@sha256:" + "a" * 64,
                        "command": ["true"],
                        "args": [],
                        "gpu_count": 1,
                        "cpu": "1000m",
                        "memory": "1Gi",
                    }
                )
            )
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = threading.Thread(
                    target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
                )
                thread.start()
                # No inherited credentials, proxy or laptop state. The only
                # transport is this local fixture; it grants no real authority.
                env = {
                    "PATH": os.environ["PATH"],
                    "HOME": directory,
                    "ADP_AGENT_AUTHORITY_ENABLED": "true",
                    "ADP_RUN_CREDENTIAL_FILE": str(credential),
                    "SIGV4_PROXY_TARGET": "https://fixture.invalid/api/agent",
                    "SIGV4_PROXY_PORT": str(server.server_port),
                }

                def invoke(*args):
                    return subprocess.run(
                        [str(cli), "superplane", *args],
                        env=env,
                        text=True,
                        capture_output=True,
                        timeout=20,
                    )

                try:
                    preview = invoke(
                        "deploy",
                        "preview",
                        "--workspace",
                        workspace,
                        "--operation-id",
                        operation,
                        "--name",
                        "fixture",
                        "--profile-id",
                        "fixture",
                        "--workload-kind",
                        "batch",
                        "--batch-options-file",
                        str(options),
                        "--handoff-file",
                        str(handoff),
                        "--execution-mode",
                        "issue-agent",
                        "--json",
                    )
                    self.assertEqual(preview.returncode, 0, preview.stderr)
                    self.assertEqual(preview.stderr, "")
                    self.assertEqual(json.loads(preview.stdout)["status"], "ok")
                    self.assertEqual(len(observed), 1)
                    path, body, authorization = observed[0]
                    self.assertEqual(
                        path, f"/superplane/v1/workspaces/{workspace}/batch-jobs/preview"
                    )
                    self.assertEqual(body["product_run_id"], "fixture-run")
                    self.assertEqual(body["execution_mode"], "issue-agent")
                    self.assertIsNone(authorization)
                    unsupported = invoke("deploy", "list")
                    self.assertEqual(unsupported.returncode, 2)
                    self.assertIn(
                        "only support deploy profiles, preview, create and execution", unsupported.stderr
                    )
                    unsupported_discovery = invoke("workspace", "list")
                    self.assertEqual(unsupported_discovery.returncode, 2)
                    self.assertIn(
                        "only support deploy profiles, preview, create and execution",
                        unsupported_discovery.stderr,
                    )
                    for args in [("--help",), ("deploy", "--help"), ("deploy", "-h"), ("deploy",)]:
                        discovery = invoke(*args)
                        self.assertEqual(discovery.returncode, 0)
                        self.assertIn("deploy {profiles|preview|create|execution}", discovery.stdout)
                        # Exit zero alone missed the packaging regression.
                        self.assertEqual(discovery.stderr, "")
                    self.assertEqual(len(observed), 1)
                finally:
                    server.shutdown()
                    thread.join(timeout=2)

    def test_worker_status_and_discovery_never_read_credentials_or_launch_helpers(self):
        with tempfile.TemporaryDirectory(prefix="worker-status-check-") as directory:
            home = Path(directory)
            cli = installed_cli(home)
            # Opening this credential blocks. External interpreters/auth/network
            # commands also fail and record a marker if discovery invokes them.
            credential = home / "credential-do-not-open"
            os.mkfifo(credential)
            bin_dir = home / "bin"
            bin_dir.mkdir()
            marker = home / "unexpected-helper"
            for name in ["python3", "curl", "jq", "aws", "node", "cat"]:
                trap = bin_dir / name
                trap.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$PROBE_MARKER"\nexit 93\n')
                trap.chmod(0o755)
            base = {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "HOME": directory,
                "PROBE_MARKER": str(marker),
                "ADP_TENANT_ID": "untrusted-tenant-not-output",
                "ADP_DEPLOYMENT": "untrusted-laptop-selection",
            }
            cases = [
                ({"ADP_AGENT_AUTHORITY_ENABLED": "true"}, (False, False, False)),
                (
                    {
                        "ADP_RUN_CREDENTIAL_FILE": str(credential),
                        "SIGV4_PROXY_TARGET": "https://private.invalid/never-output",
                        "SIGV4_PROXY_PORT": "46582",
                    },
                    (True, True, True),
                ),
                (
                    {
                        "ADP_AGENT_AUTHORITY_ENABLED": "true",
                        "SIGV4_PROXY_TARGET": "https://private.invalid/never-output",
                    },
                    (False, True, False),
                ),
            ]
            for selected, expected in cases:
                env = {**base, **selected}

                def invoke(*args):
                    return subprocess.run(
                        [str(cli), *args], env=env, text=True, capture_output=True, timeout=3
                    )

                with self.subTest(selected=sorted(selected)):
                    status = invoke("status", "--json")
                    self.assertEqual(status.returncode, 0, status.stderr)
                    self.assertEqual(status.stderr, "")
                    self.assertEqual(
                        json.loads(status.stdout),
                        {
                            "mode": "hosted-worker",
                            "scope": "local-configuration",
                            "run_credential_reference_configured": expected[0],
                            "proxy_target_configured": expected[1],
                            "proxy_port_configured": expected[2],
                            "authentication": "not_checked",
                            "authorization": "not_checked",
                            "connectivity": "not_checked",
                        },
                    )
                    plain = invoke("status")
                    self.assertEqual(plain.returncode, 0, plain.stderr)
                    self.assertIn("not checked", plain.stdout)
                    self.assertNotIn("login", plain.stdout.lower())
                    self.assertEqual(plain.stderr, "")
                    for args in [
                        ("status", "--help"),
                        ("superplane", "--help"),
                        ("superplane", "deploy", "--help"),
                        ("superplane", "capacity", "--help"),
                        ("superplane", "capacity", "-h"),
                        ("superplane", "capacity"),
                    ]:
                        result = invoke(*args)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stderr, "")
                    for args in [
                        ("status", "--json", "extra"),
                        ("status", "--unknown"),
                        ("--tenant", "foreign", "status"),
                        ("--deployment", "foreign", "status"),
                    ]:
                        result = invoke(*args)
                        self.assertEqual(result.returncode, 2)
                        self.assertNotIn("login", result.stdout + result.stderr)
                    self.assertFalse(
                        marker.exists(),
                        "local discovery executed an auth/network/credential helper",
                    )

    def test_human_status_keeps_its_existing_session_diagnostic(self):
        with tempfile.TemporaryDirectory(prefix="human-status-check-") as directory:
            cli = installed_cli(Path(directory))
            env = {"PATH": os.environ["PATH"], "HOME": directory}
            result = subprocess.run(
                [str(cli), "status", "--json"], env=env, text=True, capture_output=True, timeout=10
            )
            self.assertEqual(result.returncode, 1)
            diagnostic = json.loads(result.stdout)
            self.assertEqual(diagnostic["status"], "unavailable")
            self.assertFalse(diagnostic["detail"]["signed_in"])
            self.assertEqual(diagnostic["next_action"], "Run adp login")


if __name__ == "__main__":
    unittest.main()
