"""Exercise staged guest commands from a fresh owner shell, with a loopback API double.

No inherited login, cloud calls, inference, bundle builds or guest host are used.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

MODULE = Path(__file__).resolve().parents[1]
CLI = MODULE.parents[2] / "modules/gateway/cli"
SPEC = importlib.util.spec_from_file_location("guest_cli_bundle", MODULE / "scripts/crew_bundle.py")
BUNDLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUNDLE)
RUN_ID = "11111111-2222-4333-8444-555555555555"
SECRET = "a" * 64  # synthetic model-adapter secret, never a real credential


@pytest.fixture
def guest(tmp_path):
    root = tmp_path / "crew"
    cli = root / "host/adp"
    BUNDLE.stage_cli(CLI, cli)
    skills = cli / "skills"
    (skills / "example").mkdir(parents=True)
    (skills / "MANIFEST.json").write_text(json.dumps({
        "schema_version": 1, "version": "fixture",
        "skills": [{"name": "example", "clients": ["claude-code", "codex"], "invocation": "Use example"}],
    }))
    (skills / "example/SKILL.md").write_text("Fixture skill\n")
    home, runtime, binaries = (tmp_path / name for name in ("owner", "runtime", "bin"))
    for directory in (home, runtime, binaries):
        directory.mkdir(mode=0o700)
    (binaries / "id").write_text("#!/bin/sh\necho ec2-user\n")
    (binaries / "id").chmod(0o755)
    # Use this interpreter but do not inherit the operator's PATH, ADP or AWS state.
    (binaries / "python3").symlink_to(sys.executable)
    source = (MODULE / "image/prepare_shell.sh").read_text()
    profile = tmp_path / "profile.sh"
    profile.write_text(re.search(r"cat > /etc/profile.d/adp-dev-box-tools.sh <<'PROFILE'\n(.*?)\nPROFILE", source, re.S)
                       .group(1).replace("/run/adp-dev-box-shell", str(runtime))
                       .replace("/opt/adp/crew/current", str(root)))

    def configure(url="http://127.0.0.1:12345"):
        path = runtime / "model.env"
        path.write_text(f"ANTHROPIC_BASE_URL={url}\nANTHROPIC_API_KEY={SECRET}\n"
                        f"ANTHROPIC_MODEL=synthetic-model\nADP_CREW_RUN_ID={RUN_ID}\n")
        path.chmod(0o600)
        return path

    def run(*args, input=None, extra_env=None):
        return subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", '. "$1"; shift; "$@"', "_", str(profile), *args],
                              env={"PATH": f"{binaries}:/usr/bin:/bin", "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1",
                                   **(extra_env or {})}, input=input, text=True, capture_output=True, timeout=15)

    configure()
    return cli, home, runtime, configure, run


def test_stage_cli_uses_canonical_inventory_and_excludes_unlisted_files(tmp_path):
    source = tmp_path / "source"
    BUNDLE.stage_cli(CLI, source)
    (source / "tokens.json").write_text("synthetic forbidden extra")
    (source / "__pycache__").mkdir()
    (source / "__pycache__/extra.pyc").write_bytes(b"not shipped")
    inventory = BUNDLE.load_installer().cli_members((CLI / "adp").read_text())
    assert inventory == BUNDLE.load_installer().cli_members((CLI / "install.sh").read_text())
    target = tmp_path / "installed"
    assert BUNDLE.stage_cli(source, target) == {"cli_files": len(inventory)}
    assert {item.name for item in target.iterdir()} == set(inventory)
    for name in inventory:
        assert (target / name).read_bytes() == (CLI / name).read_bytes()
    assert os.access(target / "adp", os.X_OK)
    (source / "adp-doctor.py").unlink()
    with pytest.raises(ValueError, match="incomplete"):
        BUNDLE.stage_cli(source, tmp_path / "incomplete")


@pytest.mark.parametrize("inventory", ['CLI_FILES="adp ../token"', 'CLI_FILES="adp $(cat token)"',
                                        'CLI_FILES="adp adp"', 'CLI_FILES="adp"\nCLI_FILES="adp"'])
def test_cli_inventory_is_data_not_shell_code(inventory):
    with pytest.raises(ValueError, match="inventory"):
        BUNDLE.load_installer().cli_members(inventory)


def test_first_owner_command_has_host_binding_without_a_model_client(guest):
    _, home, _, _, run = guest
    result = run("adp", "status", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"mode": "host-run", "run_id": RUN_ID}
    assert "adp login" not in result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert not (home / ".bedrock-gateway").exists()
    assert not (home / ".adp/crew-owner-session.json").exists()


def test_gitlab_startup_uses_host_owner_session_without_laptop_login(guest, tmp_path):
    _, home, _, configure, run = guest
    # The real image includes glab, so the profile runs GitLab setup before the
    # first command. A shell fixture without glab never exercises that path.
    config = home / ".config/glab-cli/config.yml"
    glab = tmp_path / "bin/glab"
    glab.write_text(f'''#!/bin/sh
case "$*" in
  version) echo 'glab version 1.125.0' ;;
  'config path') echo '{config}' ;;
  *) exit 99 ;;
esac
''')
    glab.chmod(0o755)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Agent-RunId")))
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body == {}
            if self.path == "/agent/orchestration/owner-session":
                status, value = 201, {"access_token": "synthetic-owner-session", "gateway_url": url,
                    "expires_at": "2099-01-01T00:00:00Z", "delegation": "dev-box:synthetic:" + RUN_ID}
            else:
                # A real gateway refusal must reach the user without falling
                # back to Cognito login or storing a GitLab credential.
                assert self.path == "/auth/gitlab-cli"
                status, value = 503, {"detail": {"error": "gitlab_unavailable"}}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        configure(url)
        result = run("adp", "status", "--json")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"mode": "host-run", "run_id": RUN_ID}
        assert calls == [("/agent/orchestration/owner-session", "Bearer " + SECRET, RUN_ID),
                         ("/auth/gitlab-cli", "Bearer synthetic-owner-session", None)]
        assert "adp login" not in result.stderr and "adp tenant" not in result.stderr
        assert "503" in result.stderr
        assert SECRET not in result.stdout + result.stderr
        assert "synthetic-owner-session" not in result.stdout + result.stderr
        assert not (home / ".bedrock-gateway").exists()
        assert not config.exists()
        assert not (config.parent / ".adp-gitlab-hosts.json").exists()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("invalid", ["missing", "mode", "link", "directory_mode"])
def test_first_shell_refuses_untrusted_runtime_and_clears_inherited_binding(guest, invalid):
    _, _, runtime, _, run = guest
    settings = runtime / "model.env"
    if invalid == "missing":
        settings.unlink()
    elif invalid == "mode":
        settings.chmod(0o644)
    elif invalid == "directory_mode":
        runtime.chmod(0o755)
    else:
        settings.rename(runtime / "other")
        settings.symlink_to(runtime / "other")
    result = run("adp", "status", "--json", extra_env={"ADP_CREW_TOOLS_URL": "http://127.0.0.1:12345",
                 "ADP_CREW_TOOLS_TOKEN": SECRET, "ADP_CREW_RUN_ID": RUN_ID})
    assert result.returncode != 0
    assert "private runtime configuration missing" in result.stderr
    assert '"mode":"host-run"' not in result.stdout
    assert SECRET not in result.stdout + result.stderr


def test_staged_tools_access_and_mcp_use_host_auth_before_any_model_client(guest):
    cli, home, _, configure, run = guest
    calls = []
    access = {"schema_version": "1.0", "tools": [{"name": "adp.product_list", "ready": True, "reason": None}]}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, value):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def do_POST(self):
            calls.append(("POST", self.path))
            assert self.path == "/agent/orchestration/owner-session"
            assert self.headers["Authorization"] == "Bearer " + SECRET
            assert self.headers["X-Agent-RunId"] == RUN_ID
            self.respond({"access_token": "synthetic-owner-session", "gateway_url": url,
                          "expires_at": "2099-01-01T00:00:00Z", "delegation": "dev-box:synthetic:" + RUN_ID})

        def do_GET(self):
            calls.append(("GET", self.path))
            if self.path == "/auth/tools/access":
                assert self.headers["Authorization"] == "Bearer synthetic-owner-session"
                self.respond(access)
            else:
                assert self.path == "/tools"
                assert self.headers["Authorization"] == "Bearer " + SECRET
                self.respond({"tools": []})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        configure(url)
        result = run("adp", "tools", "status", "--access", "--json")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == access
        assert "deployment is configured" not in result.stderr and "adp login" not in result.stderr
        assert SECRET not in result.stdout + result.stderr
        wire = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n"
        for command in (("adp", "mcp"), ("python3", str(cli / "adp-mcp.py"))):
            result = run(*command, input=wire)
            assert result.returncode == 0, result.stderr
            response = json.loads(result.stdout)
            assert "result" in response, response
            assert any(tool["name"] == "adp___operation_status" for tool in response["result"]["tools"])
            assert SECRET not in result.stdout + result.stderr
        assert calls == [("POST", "/agent/orchestration/owner-session"), ("GET", "/auth/tools/access"),
                         ("GET", "/tools"), ("GET", "/tools")]
        assert (home / ".adp/crew-owner-session.json").stat().st_mode & 0o777 == 0o600
        assert not (home / ".bedrock-gateway").exists()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
