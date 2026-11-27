"""Fresh-machine prerequisite failures and first-administrator entry paths."""

import json
import os
import pty
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.parametrize("script_name,worker", [("install.sh", False), ("adp", False), ("bg-cognito-auth.sh", False), ("adp", True)])
def test_old_python_refused_before_install_or_setup_writes(cli_dir, tmp_path, path_without_aws, script_name, worker):
    python = Path(path_without_aws) / "python3"
    python.unlink()
    # Execute the actual version expression with an older interpreter version,
    # rather than merely making every Python invocation fail.
    python.write_text(
        "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c 'import sys; sys.version_info = (3, 10, 0); exec(sys.argv[1])' \"$2\"\n"
    )
    python.chmod(0o755)
    home = tmp_path / "fresh-home"
    home.mkdir()
    prefix = tmp_path / "installed"
    arguments = {
        "install.sh": ["--prefix", str(prefix), "--gateway-url", "https://gw.example.com/api", "--no-path-edit"],
        "adp": ["superplane", "deploy", "profiles"] if worker else ["claude", "setup"],
        "bg-cognito-auth.sh": ["login", "--web", "--gateway-url", "https://gw.example.com/api"],
    }
    result = subprocess.run(
        ["sh" if script_name == "install.sh" else "bash", str(cli_dir / script_name), *arguments[script_name]],
        env={**os.environ, "HOME": str(home), "PATH": path_without_aws, **({"ADP_AGENT_AUTHORITY_ENABLED": "true"} if worker else {})},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "Python 3.11 or newer is required" in result.stderr
    assert not prefix.exists()
    assert not list(home.iterdir())


def test_installer_and_version_work_with_no_aws_cli(cli_dir, tmp_path, path_without_aws):
    home = tmp_path / "fresh-home"
    home.mkdir()
    prefix = home / ".adp/bin"
    env = {**os.environ, "HOME": str(home), "PATH": path_without_aws}
    result = subprocess.run(
        ["sh", str(cli_dir / "install.sh"), "--prefix", str(prefix), "--gateway-url", "https://gw.example.com/api", "--no-path-edit"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    version = subprocess.run([str(prefix / "adp"), "version"], env=env, capture_output=True, text=True, timeout=10)
    assert version.returncode == 0, version.stderr
    assert "adp" in version.stdout
    assert json.loads((home / ".bedrock-gateway/config.json").read_text())["gateway_url"] == "https://gw.example.com/api"


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_tool_setup_uses_only_python_standard_library(run_adp, adp_home, path_without_aws, tool):
    import tomllib

    config = adp_home / ".bedrock-gateway"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({"gateway_url": "http://127.0.0.1:1/api"}))
    (config / "tokens.json").write_text(json.dumps({"access_token": "fixture", "expires_at": int(time.time()) + 3600}))
    python = Path(path_without_aws) / "python3"
    python.unlink()
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n')
    python.chmod(0o755)
    result = run_adp([tool, "setup"], extra_env={"PATH": path_without_aws})
    assert result.returncode == 0, result.stderr
    if tool == "codex":
        settings = tomllib.loads((adp_home / ".codex/config.toml").read_text())
        assert settings["model_provider"] == "adp-gateway"
        assert settings["mcp_servers"]["adp-tools"]["args"][-1] == "mcp"
    else:
        settings = json.loads((adp_home / ".claude/settings.json").read_text())
        assert settings["env"]["ANTHROPIC_BEDROCK_BASE_URL"] == "http://127.0.0.1:1/api"
        assert json.loads((adp_home / ".claude.json").read_text())["mcpServers"]["adp-tools"]["args"][-1] == "mcp"


def test_first_admin_setup_reaches_native_login_without_session_or_tenant(adp_script, adp_home, path_without_aws):
    config = adp_home / ".bedrock-gateway"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({"gateway_url": "http://127.0.0.1:1/api"}))
    master, slave = pty.openpty()
    process = subprocess.Popen(
        ["bash", str(adp_script), "admin", "setup"],
        stdin=slave,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(adp_home), "PATH": path_without_aws},
    )
    os.close(slave)
    observed = b""
    try:
        deadline = time.monotonic() + 10
        while b"Cognito username:" not in observed and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stderr], [], [], 0.1)
            if ready:
                chunk = os.read(process.stderr.fileno(), 4096)
                observed += chunk
                if not chunk:
                    break
        assert b"Cognito username:" in observed, observed.decode()
        assert b"Sign in with your Cognito administrator account" in observed
        assert not (config / "tokens.json").exists()
        assert not (adp_home / ".adp/state/admin.json").exists()
    finally:
        process.terminate()
        process.communicate(timeout=10)
        os.close(master)


@pytest.mark.parametrize("selection", ["flag", "ADP_TENANT", "ADP_TENANT_ID"])
def test_first_admin_setup_rejects_tenant_selectors(run_adp, adp_home, selection):
    config = adp_home / ".bedrock-gateway"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({"gateway_url": "http://127.0.0.1:1/api"}))
    args = ["--tenant", "tenant-example"] if selection == "flag" else []
    env = {selection: "tenant-example"} if selection != "flag" else {}
    result = run_adp([*args, "admin", "setup"], extra_env=env)
    assert result.returncode != 0
    assert "Administrator setup uses --org" in result.stderr


def test_ordinary_admin_commands_still_require_session_and_tenant(adp_script, adp_home, path_without_aws):
    config = adp_home / ".bedrock-gateway"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({"gateway_url": "http://127.0.0.1:1/api"}))
    result = subprocess.run(
        ["bash", str(adp_script), "admin", "org", "list", "--json"],
        env={**os.environ, "HOME": str(adp_home), "PATH": path_without_aws},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert json.loads(result.stdout)["error"]["code"] == "authentication_required"
