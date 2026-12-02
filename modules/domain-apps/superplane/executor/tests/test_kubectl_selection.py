"""The packaged selector never guesses a cluster or falls back outside skew."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "kubectl-build/select.py"
spec = importlib.util.spec_from_file_location("superplane_kubectl_selector", SOURCE)
selector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selector)


@pytest.mark.parametrize(
    "server,client", [(31, 31), (32, 31), (33, 34), (34, 34), (35, 34)]
)
def test_every_admitted_minor_has_a_packaged_client_within_supported_skew(
    server, client
):
    executable, arguments, describe = selector.select(
        [
            f"--adp-server-version=1.{server}",
            "--kubeconfig",
            "/private/selected",
            "get",
            "namespace",
            "original",
            "-o",
            "json",
        ]
    )
    assert executable.name == f"kubectl-1.{client}"
    assert abs(server - client) <= 1
    assert arguments == [
        "--kubeconfig",
        "/private/selected",
        "get",
        "namespace",
        "original",
        "-o",
        "json",
    ]
    assert describe is False


@pytest.mark.parametrize(
    "arguments",
    [
        ["get", "nodes"],
        ["version"],
        ["version", "--client=false"],
        ["version", "--client", "--client=false"],
        ["--adp-server-version=1.36", "get", "nodes"],
        ["--adp-server-version=1.30", "get", "nodes"],
        ["--adp-server-version=../../bin", "get", "nodes"],
        ["--adp-server-version=1.35.0", "get", "nodes"],
        ["--adp-server-version=1.35"],
        ["--adp-server-version=1.35", "--adp-server-version=1.31", "get", "nodes"],
        ["get", "--adp-server-version=1.35", "nodes"],
    ],
)
def test_missing_changed_or_unsupported_selection_never_launches(
    arguments, monkeypatch
):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid selection must refuse before any executable starts")

    monkeypatch.setattr(selector.os, "execv", forbidden)
    monkeypatch.setattr(selector.subprocess, "run", forbidden)
    assert selector.main(arguments) == 2


def test_transport_config_is_local_and_uses_original_client():
    executable, arguments, describe = selector.select(
        [
            "--kubeconfig",
            "/original",
            "config",
            "view",
            "--raw",
            "--minify",
            "-o",
            "json",
        ]
    )
    assert executable.name == "kubectl-1.31"
    assert arguments[1] == "/original"
    assert describe is False


def test_real_local_probe_preserves_client_provenance_and_reports_exact_selection(
    tmp_path, monkeypatch, capsys
):
    executable = tmp_path / "kubectl-1.31"
    provenance = {
        "clientVersion": {
            "gitVersion": "v1.31.4+adp.security.3",
            "gitCommit": "original",
            "gitTreeState": "dirty",
        }
    }
    executable.write_text(
        f"#!{sys.executable}\nprint({json.dumps(json.dumps(provenance))})\n"
    )
    executable.chmod(0o700)
    monkeypatch.setattr(selector, "CLIENT_ROOT", tmp_path)
    assert selector.main(["version", "--client=true", "-o", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["clientVersion"] == provenance["clientVersion"]
    assert payload["adpClientSelector"] == {
        "version": 1,
        "supportedServerMinors": ["1.31", "1.32", "1.33", "1.34", "1.35"],
    }


def test_selected_exec_preserves_payload_arguments_and_exit_status(tmp_path):
    executable = tmp_path / "kubectl-1.34"
    executable.write_text(
        f"#!{sys.executable}\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(7)\n"
    )
    executable.chmod(0o700)
    script = f"""import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location('selector', {str(SOURCE)!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.CLIENT_ROOT = Path({str(tmp_path)!r})
raise SystemExit(module.main(['--adp-server-version=1.35', 'apply', '-f', '-', '--server-side']))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        input="sealed document",
        text=True,
        capture_output=True,
    )
    assert result.returncode == 7
    assert json.loads(result.stdout) == ["apply", "-f", "-", "--server-side"]
