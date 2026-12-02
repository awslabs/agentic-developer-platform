"""Ordinary password sign-in uses supported endpoints and preserves failed sessions."""

import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

CLI = Path(__file__).parents[2] / "cli"
sys.path.insert(0, str(CLI))
common = importlib.import_module("adp_common")

spec = importlib.util.spec_from_file_location("password_login", CLI / "adp-login.py")
login = importlib.util.module_from_spec(spec)
spec.loader.exec_module(login)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(common, "deployment", lambda: None)
    monkeypatch.setattr(common, "crew_binding", lambda: None)
    common.write_json(tmp_path / "config.json", {"gateway_url": "https://adp.example/api", "keep": "retained"})
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"username":"member","password":"password-secret","software_token_mfa_code":"123456"}'))
    return tmp_path


@pytest.mark.parametrize("challenge", (None, "SOFTWARE_TOKEN_MFA"))
def test_member_identity_is_verified_before_saving_without_admin_or_aws(setup, monkeypatch, capsys, challenge):
    calls = []
    tokens = {
        "access_token": "access-secret",
        "id_token": "id-secret",
        "refresh_token": "refresh-secret",
        "expires_in": 3600,
        "client_id": "native-cli",
        "user_pool_id": "pool",
        "region": "us-east-1",
    }

    def request(_self, method, path, body=None, **kwargs):
        calls.append((method, path, body, kwargs))
        if path == "/auth/cli/password":
            return {"challenge": challenge, "continuation": "continuation-secret"} if challenge else tokens
        if path == "/auth/cli/challenge":
            assert body == {"continuation": "continuation-secret", "responses": {"SOFTWARE_TOKEN_MFA_CODE": "123456"}}
            return tokens
        assert path == "/auth/me" and kwargs["token"] == tokens["access_token"]
        return {"user_id": "ordinary-member", "org_id": "organization", "is_admin": False}

    monkeypatch.setattr(common.Api, "request", request)
    assert login.main(["--gateway-url", "https://adp.example/api", "--credentials-stdin", "--json"]) == 0
    output = capsys.readouterr()
    assert "secret" not in output.out + output.err and "123456" not in output.out + output.err
    assert json.loads(output.out)["detail"]["is_admin"] is False
    assert common.read_private_json(setup / "tokens.json")["refresh_token"] == tokens["refresh_token"]
    assert common.read_private_json(setup / "config.json")["refresh_via"] == "gateway"
    assert all(path != "/auth/cli/admin-session" for _, path, _, _ in calls)


@pytest.mark.parametrize("failure", ("password", "identity", "malformed", "oversized"))
def test_failed_login_never_changes_existing_credentials(setup, monkeypatch, capsys, failure):
    common.write_json(setup / "tokens.json", {"retained": "original"})
    before = {p.name: p.read_bytes() for p in setup.iterdir() if p.is_file()}
    if failure == "oversized":
        monkeypatch.setattr(sys, "stdin", io.StringIO('"' + "secret" * 6000 + '"'))
    elif failure == "malformed":
        monkeypatch.setattr(sys, "stdin", io.StringIO('["password-secret"]'))

    def request(_self, method, path, body=None, **kwargs):
        if failure == "identity" and path.endswith("password"):
            return {"access_token": "secret"}
        raise common.CliError("Authentication failed.", "authentication_failed", 2)

    monkeypatch.setattr(common.Api, "request", request)
    assert login.main(["--gateway-url", "https://adp.example/api", "--credentials-stdin", "--json"]) != 0
    assert {p.name: p.read_bytes() for p in setup.iterdir() if p.is_file()} == before
    assert "secret" not in capsys.readouterr().out


def test_different_named_deployment_is_refused_before_credentials(setup, monkeypatch):
    monkeypatch.setattr(common, "deployment", lambda: SimpleNamespace(gateway_url="https://selected.example/api", config_dir=setup))
    with pytest.raises(common.CliError, match="differs"):
        common.Api(gateway="https://other.example/api")


@pytest.mark.parametrize(
    "url",
    [
        "http://public.example/api",
        "https://user:password-secret@adp.example/api",
        "https://adp.example/api?token=secret",
        "https://adp.example/other",
    ],
)
def test_unsafe_destination_is_refused_before_sending_credentials(setup, url):
    with pytest.raises(common.CliError, match="HTTPS gateway URL") as error:
        common.Api(gateway=url)
    assert "secret" not in str(error.value)


def test_first_sign_in_can_initialize_the_selected_deployment(setup, monkeypatch):
    (setup / "config.json").unlink()
    tokens = {
        "access_token": "access-secret",
        "id_token": "id-secret",
        "refresh_token": "refresh-secret",
        "expires_in": 3600,
        "client_id": "native-cli",
        "user_pool_id": "pool",
        "region": "us-east-1",
    }
    monkeypatch.setattr(common, "deployment", lambda: SimpleNamespace(gateway_url="https://selected.example/api", config_dir=setup))
    client = common.Api(gateway="https://selected.example")
    common.save_session(tokens, gateway=client.base)
    assert common.read_private_json(setup / "config.json")["gateway_url"] == "https://selected.example/api"


@pytest.mark.parametrize(
    "arguments,success",
    [
        (["--method", "password", "--credentials-stdin", "--json"], True),
        (["--credentials-stdin"], False),
        (["--method", "password", "--no-browser"], False),
        (["--method", "unsupported"], False),
        (["--password=password-secret"], False),
    ],
)
def test_real_shell_dispatch_is_explicit_and_never_echoes_argv_secrets(arguments, success):
    body = re.search(r"cmd_login\(\) \{.*?\n\}", (CLI / "adp").read_text(), re.S).group()
    script = (
        """set -eu
print_error() { printf '%s\\n' "$*" >&2; }
stored_gateway_url() { echo https://adp.example/api; }
require_url_matches_selected_deployment() { echo "$1"; }
adp_dir() { echo /installed/cli; }
python3() { printf '%s\\n' "$@"; }
core() { exit 80; }
setup_gitlab_session() { printf '%s\\n' 'gitlab-session-setup'; }
"""
        + body
        + '\ncmd_login "$@"\n'
    )
    result = subprocess.run(["bash", "-c", script, "login", *arguments], capture_output=True, text=True)
    assert (result.returncode == 0) is success
    assert "password-secret" not in result.stdout + result.stderr
    if success:
        assert result.stdout.splitlines() == [
            "/installed/cli/adp-login.py",
            "--gateway-url",
            "https://adp.example/api",
            "--credentials-stdin",
            "--json",
        ]
        assert result.stderr.strip() == "gitlab-session-setup"
