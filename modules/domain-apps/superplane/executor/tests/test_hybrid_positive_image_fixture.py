"""Check that the offline positive diagnostic refuses unreviewed inputs."""

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from subprocess import DEVNULL, CompletedProcess
from types import SimpleNamespace

import pytest


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "check_hybrid_isolated",
        SimpleNamespace(check=lambda *args: None, checked=lambda *args: None),
    )
    path = (
        Path(__file__).resolve().parents[2]
        / "images/native-node/check_hybrid_positive_isolated.py"
    )
    spec = importlib.util.spec_from_file_location("positive_hybrid_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def approved(tmp_path, monkeypatch, isolated):
    def pinned(name, content):
        path = tmp_path / name
        path.write_bytes(content)
        return path, hashlib.sha256(content).hexdigest()

    manifest, manifest_digest = pinned("manifest.yaml", b"fixture-manifest")
    config, config_digest = pinned("nodeconfig.json", b"fixture-config")
    fixture, fixture_digest = pinned("ssm-transport", b"fixture-executable")
    options = SimpleNamespace(
        nodeadm_sha256="a" * 64,
        descriptor=tmp_path / "descriptor.json",
        descriptor_sha256="b" * 64,
        manifest=manifest,
        manifest_sha256=manifest_digest,
        config=config,
        config_sha256=config_digest,
        fixture=fixture,
        fixture_sha256=fixture_digest,
        expected_node_uid="fixture-node-uid",
    )
    original_iterdir = Path.iterdir
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda path: (
            [SimpleNamespace(name="lo")]
            if str(path) == "/sys/class/net"
            else original_iterdir(path)
        ),
    )
    monkeypatch.setattr(isolated, "check", lambda *args: None)
    monkeypatch.setattr(
        isolated, "checked", lambda *args: CompletedProcess([], 0, "active\n", "")
    )
    for key in os.environ:
        if key.startswith("AWS_") and key != "AWS_EC2_METADATA_DISABLED":
            monkeypatch.delenv(key)
    return options


def test_positive_diagnostic_invokes_real_init_command_only_after_reviewed_inputs(
    isolated, approved, monkeypatch
):
    pids = iter((42, 43))
    monkeypatch.setattr(isolated, "agent_pid", lambda: next(pids))
    invoked = []

    def command(arguments, **kwargs):
        invoked.append((arguments, kwargs))
        if arguments[1] == "begin":
            return CompletedProcess(
                arguments, 0, b"11111111-1111-4111-8111-111111111111", b""
            )
        if arguments[1] == "finish":
            return CompletedProcess(
                arguments,
                0,
                json.dumps(
                    {
                        "command_id": arguments[2],
                        "agent_pid": 43,
                        "node_uid": approved.expected_node_uid,
                        "result": "completed-after-restart",
                    }
                ).encode(),
                b"",
            )
        return CompletedProcess(arguments, 0, b"", b"")

    monkeypatch.setattr(isolated.subprocess, "run", command)
    result = isolated.run(approved)
    assert result["node_uid"] == approved.expected_node_uid
    assert [arguments[1] for arguments, _ in invoked] == ["begin", "init", "finish"]
    init, kwargs = invoked[1]
    assert init[:2] == ["/usr/bin/superplane-hybrid-nodeadm", "init"]
    assert init[2] == "--config-source"
    assert init[3].startswith("file:///proc/self/fd/")
    assert init[4:] == [
        "--private-mode",
        "--manifest-override",
        approved.manifest.as_uri(),
    ]
    assert kwargs["pass_fds"] and kwargs["stderr"] == DEVNULL
    assert kwargs["env"]["AWS_EC2_METADATA_DISABLED"] == "true"


@pytest.mark.parametrize("active", [False, True])
def test_positive_diagnostic_refuses_without_running_kubelet_or_ssm_restart(
    isolated, approved, monkeypatch, active
):
    pids = iter((42, 43 if not active else 42))
    monkeypatch.setattr(isolated, "agent_pid", lambda: next(pids))
    if not active:
        monkeypatch.setattr(
            isolated, "checked", lambda *args: CompletedProcess([], 3, "inactive\n", "")
        )

    def command(arguments, **kwargs):
        if arguments[1] == "begin":
            return CompletedProcess(
                arguments, 0, b"11111111-1111-4111-8111-111111111111", b""
            )
        if arguments[1] == "finish":
            pytest.fail("unverified init reached receipt")
        return CompletedProcess(arguments, 0, b"", b"")

    monkeypatch.setattr(isolated.subprocess, "run", command)
    with pytest.raises(ValueError, match="did not restart SSM or start kubelet"):
        isolated.run(approved)


@pytest.mark.parametrize(
    "invalid", ["network", "credentials", "manifest", "config", "fixture"]
)
def test_positive_diagnostic_refuses_before_init(
    isolated, approved, monkeypatch, invalid
):
    if invalid == "network":
        monkeypatch.setattr(
            Path, "iterdir", lambda path: [SimpleNamespace(name="eth0")]
        )
    elif invalid == "credentials":
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fixture-only")
    else:
        getattr(approved, invalid).write_bytes(b"unreviewed")
    monkeypatch.setattr(
        isolated.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("unreviewed input reached SSM/init"),
    )
    with pytest.raises(ValueError):
        isolated.run(approved)
