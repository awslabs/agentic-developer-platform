"""Opt-in vendor regression: ADP setup, interactive startup and helper renewal.

Run with ADP_TEST_CLAUDE_BIN=/absolute/path/to/claude python3 -m pytest -q
modules/gateway/tests/cli/test_claude_interactive_transport.py. Nothing is downloaded. The vendor
process receives a fresh HOME, synthetic credentials, no tools/MCP, loopback API
endpoints, a non-forwarding HTTP(S) proxy and a disabled git transport.
"""

import fcntl
import http.server
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
MODEL = "us.anthropic.claude-local-test-v1:0"
BINARY = os.environ.get("ADP_TEST_CLAUDE_BIN")
TOKENS = ("offline-helper-one", "offline-helper-two")
pytestmark = pytest.mark.skipif(not BINARY, reason="set ADP_TEST_CLAUDE_BIN to opt in to the installed vendor test")


def _sse_response(index):
    message = {
        "id": f"msg_local_{index}",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    }
    events = [
        ("message_start", {"type": "message_start", "message": message}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"ADP_LOCAL_RESPONSE_{index}"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events).encode()


@pytest.fixture
def gateway():
    requests = []
    lock = threading.Lock()

    class Stub(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_CONNECT(self):  # noqa: N802 - BaseHTTPRequestHandler protocol
            self._reply()

        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler protocol
            self._reply()

        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler protocol
            self._reply()

        def _reply(self):
            target = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", 0))
            if length > 1024 * 1024:
                self.send_error(413)
                return
            raw = self.rfile.read(length)
            body = json.loads(raw) if raw else {}
            authorization = self.headers.get("Authorization")
            version = next((i + 1 for i, token in enumerate(TOKENS) if authorization == f"Bearer {token}"), None)
            row = {
                "method": self.command,
                "path": target.path,
                "authorization_present": bool(authorization),
                "helper_version": version,
                "x_api_key_matches_helper": version is not None and self.headers.get("X-Api-Key") == TOKENS[version - 1],
                "model": body.get("model"),
                "max_tokens": body.get("max_tokens"),
            }
            is_model = self.command == "POST" and target.path == "/api/v1/messages"
            with lock:
                requests.append(row)
                index = sum(r["path"] == "/api/v1/messages" and r["method"] == "POST" for r in requests)
            # This server never opens an upstream connection, even for CONNECT.
            if self.command == "CONNECT" or target.hostname not in (None, "127.0.0.1"):
                status, payload, content_type = 502, b"{}", "application/json"
            elif is_model and version is not None:
                status, payload, content_type = 200, _sse_response(index), "text/event-stream"
            elif target.path == "/api/v1/models":
                status, payload, content_type = (
                    200,
                    json.dumps(
                        {
                            "data": [{"id": MODEL, "type": "model", "display_name": "Local test model", "created_at": "2026-01-01T00:00:00Z"}],
                            "has_more": False,
                        }
                    ).encode(),
                    "application/json",
                )
            elif target.path == "/api/v1/messages/count_tokens":
                status, payload, content_type = 200, b'{"input_tokens":1}', "application/json"
            else:
                status, payload, content_type = 401, b'{"error":"local_test_unexpected_request"}', "application/json"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _installed_setup(tmp_path, endpoint):
    home, workspace, installed = (tmp_path / part for part in ("home", "workspace", "cli"))
    for directory in (home / ".claude", home / ".bedrock-gateway", workspace, installed):
        directory.mkdir(parents=True)
    for name in ("adp", "adp_deployments.py", "adp_mcp_config.py"):
        shutil.copy2(CLI / name, installed / name)
    (installed / "adp").chmod(0o700)
    core = installed / "bg-cognito-auth.sh"
    core.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        '[ "${1:-}" = token ] || exit 2\n'
        'printf "called\\n" >> "$HOME/helper-calls"\n'
        'cat "$HOME/helper-token"\n'
    )
    core.chmod(0o700)
    (home / "helper-token").write_text(TOKENS[0] + "\n")
    (home / ".bedrock-gateway/config.json").write_text(json.dumps({"gateway_url": endpoint + "/api"}))
    (home / ".bedrock-gateway/tokens.json").write_text(
        json.dumps(
            {
                "access_token": TOKENS[0],
                "expires_at": int(time.time()) + 3600,
            }
        )
    )
    settings_path = home / ".claude/settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "model": MODEL,
                "permissions": {"allow": ["Read"]},
                "env": {
                    "CLAUDE_CODE_USE_BEDROCK": "1",
                    "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
                    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
                    "ANTHROPIC_BEDROCK_BASE_URL": endpoint + "/stale",
                    "ANTHROPIC_API_KEY": "offline-stale-api-key",
                    "ANTHROPIC_AUTH_TOKEN": "offline-stale-bearer",
                    "CLAUDE_CODE_OAUTH_TOKEN": "offline-stale-oauth",
                },
            }
        )
    )
    # Startup must not use a real user's git/SSH credentials or external helper.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("git", "ssh"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o700)
    env = {
        "HOME": str(home),
        "ADP_HOME": str(home / ".adp"),
        "PATH": str(bin_dir) + ":/usr/bin:/bin",
        "SHELL": "/bin/bash",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "HTTP_PROXY": endpoint,
        "HTTPS_PROXY": endpoint,
        "ALL_PROXY": endpoint,
        "NO_PROXY": "127.0.0.1,localhost",
        "GIT_SSH_COMMAND": "/bin/false",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "32",
        "MAX_THINKING_TOKENS": "0",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": str(tmp_path / "empty-aws-config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "empty-aws-credentials"),
        "AWS_ENDPOINT_URL": endpoint,
        "AWS_ENDPOINT_URL_BEDROCK": endpoint,
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": endpoint,
        "AWS_ENDPOINT_URL_STS": endpoint,
    }
    result = subprocess.run(
        ["/bin/bash", str(installed / "adp"), "claude", "setup"], cwd=workspace, env=env, capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    settings = json.loads(settings_path.read_text())
    assert settings["model"] == MODEL
    assert settings["permissions"] == {"allow": ["Read"]}
    assert settings["env"]["ANTHROPIC_BASE_URL"] == endpoint + "/api"
    assert settings["env"]["CLAUDE_CODE_USE_BEDROCK"] == "0"
    assert settings["env"]["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"] == "0"
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    config_path = home / ".claude.json"
    config = json.loads(config_path.read_text())
    config.update(
        {
            "hasCompletedOnboarding": True,
            "lastOnboardingVersion": "2.1.303",
            "theme": "dark",
            "projects": {str(workspace): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True, "projectOnboardingSeenCount": 1}},
        }
    )
    config_path.write_text(json.dumps(config))
    return home, workspace, env


@pytest.mark.parametrize("rotate_helper", [False, True], ids=["generated-settings", "helper-renewal"])
def test_setup_transport_works_at_interactive_startup_and_first_prompt(tmp_path, gateway, rotate_helper):
    assert BINARY and Path(BINARY).is_file(), "ADP_TEST_CLAUDE_BIN must name an installed binary"
    endpoint, requests = gateway
    home, workspace, env = _installed_setup(tmp_path, endpoint)
    debug = tmp_path / "vendor.debug.log"
    command = [
        str(Path(BINARY).resolve()),
        "--debug-file",
        str(debug),
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--permission-mode",
        "default",
        "--name",
        "Local transport regression",
        "--tools",
        "",
    ]
    if rotate_helper:
        # Override only cadence for this test. All transport/helper settings are
        # the real setup output. Native renewal may serve one cached result while
        # refreshing in the background, so observe the following prompt as well.
        command += ["--settings", '{"env":{"CLAUDE_CODE_API_KEY_HELPER_TTL_MS":"0"}}']
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    process = subprocess.Popen(command, cwd=workspace, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    terminal = bytearray()

    def screen():
        return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", terminal.decode(errors="replace"))

    def wait_for(predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    terminal.extend(os.read(master, 65536))
                except OSError:
                    break
            if predicate():
                return
            if process.poll() is not None:
                break
        pytest.fail(f"Vendor did not complete local transport step; request metadata={requests!r}; debug={debug}; terminal={screen()[-1500:]}")

    def model_requests():
        return [r for r in requests if r["method"] == "POST" and r["path"] == "/api/v1/messages"]

    try:
        started = time.monotonic()
        wait_for(lambda: debug.exists() and "showSetupScreens() completed" in debug.read_text() and time.monotonic() - started > 1)
        assert not model_requests(), "Startup unexpectedly invoked a model"
        assert not any("inference-profiles" in r["path"] or "/model/" in r["path"] for r in requests)
        count = 3 if rotate_helper else 1
        for index in range(1, count + 1):
            if index == 2:
                (home / "helper-token").write_text(TOKENS[1] + "\n")
            os.write(master, b"Reply with OK.\r")
            wait_for(lambda: f"ADP_LOCAL_RESPONSE_{index}" in screen())
            # Allow the UI to finish rendering and the helper refresh to settle.
            after_response = time.monotonic()
            wait_for(lambda: time.monotonic() - after_response > 0.3)
        messages = model_requests()
        assert len(messages) == count
        assert all(r["model"] == MODEL and r["max_tokens"] == 32 for r in messages)
        assert all(r["helper_version"] is not None and r["x_api_key_matches_helper"] for r in messages)
        assert messages[0]["helper_version"] == 1
        if rotate_helper:
            assert messages[-1]["helper_version"] == 2
            assert len((home / "helper-calls").read_text().splitlines()) >= 2
        assert "[3p-model-memory]" not in debug.read_text()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
        os.close(master)
