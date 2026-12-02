"""Evaluator client setup must never replace an operator's shared login."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

HARNESS = Path(__file__).resolve().parents[2] / "eval" / "product_context"
sys.path.insert(0, str(HARNESS))
import targets  # noqa: E402


def make_target(directory):
    target = targets.Target.__new__(targets.Target)
    target.directory = directory
    target.base = "https://gateway.example.test"
    target.config = {"cli": "/test/bin/adp"}
    target.sessions = {"owner": {
        "access_token": "test-owner-access", "refresh_token": "test-owner-refresh",
        "region": "us-east-1", "client_id": "test-client", "user_pool_id": "test-pool",
    }}
    target.environments = {}
    return target


@pytest.mark.parametrize("existing_legacy_alias", [False, True])
def test_real_resolver_keeps_same_gateway_test_login_out_of_operator_store(
        tmp_path, monkeypatch, existing_legacy_alias):
    operator = tmp_path / "operator-login"
    operator.mkdir(mode=0o700)
    config = {"gateway_url": "https://gateway.example.test/api"}
    original = {"access_token": "operator-session-must-survive"}
    (operator / "config.json").write_text(json.dumps(config))
    (operator / "tokens.json").write_text(json.dumps(original))
    before = {p.name: p.read_bytes() for p in operator.iterdir()}

    path = HARNESS.parents[2] / "gateway" / "cli" / "adp_deployments.py"
    spec = importlib.util.spec_from_file_location("context_test_deployments", path)
    resolver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(resolver)
    monkeypatch.setattr(resolver, "legacy_home_config_dir", lambda: operator)
    monkeypatch.setenv("ADP_TENANT_ID", "operator-tenant")
    monkeypatch.setenv("ADP_LEGACY_CONFIG_DIR", str(operator))
    monkeypatch.setenv("BG_CONFIG_DIR", str(operator))

    target = make_target(tmp_path / "qualification")
    client_root = target.directory / "cli-owner"
    if existing_legacy_alias:
        client_root.mkdir(parents=True, mode=0o700)
        record = {"gateway_url": config["gateway_url"], "id": "default", "legacy": True}
        (client_root / "deployments.json").write_text(json.dumps({
            "schema_version": 1, "default": "default",
            "deployments": {"default": record, "qualification": record},
        }))
        (client_root / "deployments.json").chmod(0o600)

    def actual_resolver(command, *, env, **kwargs):
        # Execute the real registry/legacy-adoption logic without a network CLI.
        with patch.dict(os.environ, env, clear=True):
            if command[2:4] == ["deployment", "add"]:
                resolver.add("qualification", target.base)
                return 0, "{}"
            return 0, json.dumps(resolver.resolve().environment())

    monkeypatch.setattr(targets, "run", actual_resolver)
    target.clients("owner")
    env = target.environments["owner"]
    assert "ADP_TENANT_ID" not in env
    root = Path(env["BG_CONFIG_DIR"])
    assert root.is_relative_to(client_root)
    assert json.loads((root / "tokens.json").read_text()) == target.sessions["owner"]
    assert {p.name: p.read_bytes() for p in operator.iterdir()} == before


@pytest.mark.parametrize("escape", ["resolver", "token_symlink", "legacy_symlink"])
def test_auth_path_escape_is_rejected_before_operator_credentials_are_written(tmp_path, monkeypatch, escape):
    operator = tmp_path / "operator"
    operator.mkdir()
    (operator / "tokens.json").write_text("operator-session")
    (operator / "config.json").write_text("operator-config")
    target = make_target(tmp_path / "qualification")
    client_root = target.directory / "cli-owner"
    client_root.mkdir(parents=True)
    store = client_root / "test-auth"
    store.mkdir()
    if escape == "token_symlink":
        (store / "tokens.json").symlink_to(operator / "tokens.json")
    elif escape == "legacy_symlink":
        (client_root / "legacy-auth").symlink_to(operator, target_is_directory=True)

    def escaped_resolver(command, *, env, **kwargs):
        if command[2:4] == ["deployment", "add"]:
            return 0, "{}"
        return 0, json.dumps({
            "BG_CONFIG_DIR": str(operator if escape == "resolver" else store),
            "ADP_LEGACY_CONFIG_DIR": str(client_root / "legacy-auth"),
            "ADP_STATE_DIR": str(client_root / "state"),
            "ADP_RUNTIME_DIR": str(client_root / "runtime"),
            "ADP_LOG_DIR": str(client_root / "logs"),
        })

    monkeypatch.setattr(targets, "run", escaped_resolver)
    with pytest.raises(targets.Unavailable, match="cli_storage_outside_qualification"):
        target.clients("owner")
    assert (operator / "tokens.json").read_text() == "operator-session"
    assert (operator / "config.json").read_text() == "operator-config"
    assert not target.environments


def test_checkout_cli_without_execute_permission_initializes_isolated_client(tmp_path):
    source = HARNESS.parents[2] / "gateway" / "cli"
    checkout = tmp_path / "checkout-cli"
    shutil.copytree(source, checkout, ignore=shutil.ignore_patterns("__pycache__"))
    cli = checkout / "adp"
    cli.chmod(0o644)
    target = make_target(tmp_path / "qualification")
    target.config["cli"] = str(cli)

    target.clients("owner")

    root = Path(target.environments["owner"]["BG_CONFIG_DIR"])
    assert root.is_relative_to(target.directory / "cli-owner")
    assert json.loads((root / "tokens.json").read_text()) == target.sessions["owner"]
    assert cli.stat().st_mode & 0o111 == 0
