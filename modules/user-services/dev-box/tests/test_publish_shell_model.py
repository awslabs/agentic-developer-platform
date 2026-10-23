"""Offline fixture for the private, per-boot owner credential."""

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

IMAGE = Path(__file__).resolve().parents[1] / "image"
SPEC = importlib.util.spec_from_file_location("publisher", IMAGE / "publish_shell_model.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)
RUN = "11111111-2222-4333-8444-555555555555"
PAYLOAD = {"run_id": RUN, "model_id": "approved-model", "base_url": "http://127.0.0.1:12345", "secret": "a" * 64}


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "adp"
    root.mkdir(mode=0o700)
    (root / "crew-ready").write_text(json.dumps({"run_id": RUN, "lease_generation": 2}))
    (root / "crew-model.json").write_text(json.dumps({"run_id": RUN, "lease_generation": 2, "model_id": "approved-model"}))
    return root, tmp_path / "shell", tmp_path / "owner-home"


def publish(host, payload=PAYLOAD):
    root, directory, _ = host
    publisher.publish(payload, root=root, directory=directory, owner_uid=os.getuid(),
                      owner_gid=os.getgid(), trusted_uid=os.getuid())


def test_publishes_only_private_runtime_and_removes_on_shutdown(host):
    root, directory, home = host
    home.mkdir()
    publish(host)
    secret = directory / "model.env"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert secret.stat().st_uid == os.getuid()
    assert secret.read_text() == ("ANTHROPIC_BASE_URL=http://127.0.0.1:12345\nANTHROPIC_API_KEY=" + "a" * 64 +
                                  "\nANTHROPIC_MODEL=approved-model\nADP_CREW_RUN_ID=" + RUN + "\n")
    assert not list(home.iterdir())
    publisher.remove(directory=directory, owner_uid=os.getuid(), owner_gid=os.getgid())
    assert not secret.exists()
    publisher.remove(directory=directory, owner_uid=os.getuid(), owner_gid=os.getgid())


@pytest.mark.parametrize("change", [
    {"run_id": "00000000-0000-0000-0000-000000000000"}, {"model_id": "other"},
    {"secret": "bad\nOPENAI_API_KEY=other"}, {"base_url": "http://example.com:12345"},
])
def test_refuses_misattribution_or_injection(host, change):
    with pytest.raises(ValueError):
        publish(host, {**PAYLOAD, **change})
    assert not host[1].exists()


def test_refuses_changed_authority_and_symlink_or_unsafe_directory(host):
    root, directory, _ = host
    (root / "crew-ready").write_text(json.dumps({"run_id": RUN, "lease_generation": 3}))
    with pytest.raises(ValueError, match="authority changed"):
        publish(host)
    (root / "crew-ready").write_text(json.dumps({"run_id": RUN, "lease_generation": 2}))
    directory.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="untrusted owner runtime directory"):
        publish(host)
    directory.unlink()
    publish(host)
    (directory / "model.env").chmod(0o644)
    publish(host)
    assert stat.S_IMODE((directory / "model.env").stat().st_mode) == 0o600
    directory.chmod(0o777)
    with pytest.raises(ValueError, match="untrusted owner runtime directory"):
        publish(host)


def test_image_installs_only_a_restricted_root_helper_and_cleans_up_on_stop():
    base = (IMAGE / "base.pkr.hcl").read_text()
    shell = (IMAGE / "prepare_shell.sh").read_text()
    from test_install_crew import INSTALLER
    assert 'source      = "${path.root}/publish_shell_model.py"' in base
    assert "sudo install -m 0700 -o root -g root /tmp/adp-publish-shell-model.py" in base
    assert "agent ALL=(root) NOPASSWD: /usr/bin/python3 -I /opt/adp/crew/publish_shell_model.py" in shell
    assert "ExecStopPost=+/usr/bin/python3 -I /opt/adp/crew/publish_shell_model.py --remove" in INSTALLER.UNIT
