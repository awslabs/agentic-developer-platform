"""Real filesystem/key helpers across first boot, stop/start and a new-image Replace.

Only service execution and the remote gateway are substitutes: trust receipts, host keys,
certificates, provisioning markers, owner runtime publication and readiness checks are real.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_restore_crew_host import IMAGE, RESTORE, VERIFY, _fresh, host  # noqa: F401


def helper(name):
    spec = importlib.util.spec_from_file_location("lifecycle_" + name, IMAGE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ENROLL = helper("write_enrollment")
CERT = helper("write_host_certificate")
SHELL = helper("publish_shell_model")
RUNS = ("11111111-2222-4333-8444-555555555555", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


def private_text(path, content):
    path.write_text(content)
    path.chmod(0o600)


@pytest.mark.parametrize("new_image", [False, True], ids=["stop-start", "new-image-replace"])
def test_checkpoint_free_boots_keep_owner_data_and_replace_run_authority(host, tmp_path, monkeypatch, new_image):  # noqa: F811
    monkeypatch.setenv("ADP_CREW_CHECKPOINTS_ENABLED", "false")
    root, home, fresh, _ = _fresh(host)
    client_certificate = (root / "crew-host" / "client-ca.pem").read_text()
    scope = {**fresh, "run_id": RUNS[0]}
    # The controller uses install -d -m 0700 for protected state. mkdir(parents=True)
    # would create its intermediate parents with modes inherited from the test shell.
    state = home / ".adp-host"
    state.mkdir(mode=0o700)
    (state / "home").mkdir(mode=0o700)
    owner_home = state / "home" / "ec2-user"
    owner_home.mkdir(mode=0o700)
    owner_file = owner_home / "design.md"
    owner_file.write_text("owner work must survive both boots")
    shared = home / ".adp-host" / "workspace"
    shared.mkdir(mode=0o700)
    (shared / "coach.py").write_text("print('retained checkout')")
    owner_ca = owner_home / "gateway-ca.pem"
    owner_ca.symlink_to(root / "crew-host" / "client-ca.pem")
    runtime = tmp_path / "owner-runtime"
    profile = tmp_path / "installed-profile.json"
    configured = []
    service_calls = []

    def publish_trust(current):
        (root / "crew-host").mkdir(mode=0o700, exist_ok=True)
        private_text(root / "crew-host" / "client-ca.pem", client_certificate)
        authority = {key: current[key] for key in RESTORE.SCOPE_FIELDS}
        authority["gateway_fingerprint"] = hashlib.sha256(RESTORE.ssl.PEM_cert_to_DER_cert(client_certificate)).hexdigest()
        private_text(root / "crew-host.json", json.dumps(authority))
        private_text(root / "crew-model.json", json.dumps({
            "run_id": current["run_id"], "lease_generation": current["lease_generation"], "model_id": "approved-model",
        }))
        private_text(root / "crew-checkpoints.json", json.dumps({
            "run_id": current["run_id"], "lease_generation": current["lease_generation"], "enabled": False,
        }))
        private_text(profile, json.dumps({"revision": current["profile_revision"]}))

    def no_checkpoint_fetch(*args, **kwargs):
        pytest.fail("basic stop/start or retained-workspace Replace cannot require checkpoint storage")

    common = dict(root=root, home=home, uid=os.getuid(), agent_uid=os.getuid(), agent_gid=os.getgid(),
                  opener=SimpleNamespace(open=no_checkpoint_fetch), run=lambda command, **kwargs: service_calls.append(command),
                  configure=lambda path: configured.append(path))
    chowns = []
    original_chown = RESTORE.os.chown

    def record_chown(path, uid, gid):
        chowns.append(str(path))
        return original_chown(path, uid, gid)

    monkeypatch.setattr(RESTORE.os, "chown", record_chown)
    publish_trust(scope)
    first_key = ENROLL.generate_key(root=root, trusted_uid=os.getuid())
    first_fingerprint = CERT.generate_certificate(root=root / "crew-host", authority_file=root / "crew-host.json", uid=os.getuid())
    assert RESTORE.ensure_host(scope, None, **common) == "restored"
    protected = str(home / ".adp-host")
    assert not any(path.startswith(protected + "/home/") or path.startswith(protected + "/ssh-host-keys/") for path in chowns)
    payload = {"run_id": scope["run_id"], "model_id": "approved-model", "base_url": "http://127.0.0.1:12345", "secret": "a" * 64}
    SHELL.publish(payload, root=root, directory=runtime, owner_uid=os.getuid(), owner_gid=os.getgid(), trusted_uid=os.getuid(), home=owner_home)
    (home / "memory.db").write_bytes(b"Crew conversation state")
    old_marker = RESTORE.read_marker(home, os.getuid())
    assert json.loads((root / "crew-restore.json").read_text()) == {"checkpoint_id": None, "manifest_sha256": None}

    # The real shutdown helper removes the boot credential. EC2 stop/start and Replace
    # discard tmpfs, while the same EBS-backed Crew/owner homes stay mounted next boot.
    SHELL.remove(directory=runtime, owner_uid=os.getuid(), owner_gid=os.getgid())
    assert not (runtime / "model.env").exists()
    shutil.rmtree(root)
    root.mkdir(mode=0o700)
    next_scope = {**scope, "run_id": RUNS[1]}
    if new_image:
        next_scope.update(lease_generation=scope["lease_generation"] + 1,
                          instance_ref="i-22222222", private_ip="10.2.3.5", profile_revision="new-image-profile")
    publish_trust(next_scope)
    second_key = ENROLL.generate_key(root=root, trusted_uid=os.getuid())
    second_fingerprint = CERT.generate_certificate(root=root / "crew-host", authority_file=root / "crew-host.json", uid=os.getuid())
    assert second_key != first_key and second_fingerprint != first_fingerprint
    assert owner_ca.is_symlink() and owner_ca.read_text() == client_certificate
    # A partial first attempt in this new boot contains no run ID. It can be retired
    # only after current root authority and the retained owner marker have been verified.
    private_text(root / "crew-restore.json", json.dumps({"checkpoint_id": None, "manifest_sha256": None}))
    assert RESTORE.ensure_host(next_scope, None, **common) == "resumed"
    assert RESTORE.read_marker(home, os.getuid())["resume_count"] == old_marker["resume_count"] + 1
    assert (home / "memory.db").read_bytes() == b"Crew conversation state"
    assert owner_file.read_text() == "owner work must survive both boots"
    assert (shared / "coach.py").read_text() == "print('retained checkout')"
    assert configured == [home, home]
    assert service_calls == [
        ["systemctl", "start", "adp-crew.service"],
        ["systemctl", "start", "adp-crew-host.service"],
    ] * 2

    with pytest.raises(ValueError):
        SHELL.publish(payload, root=root, directory=runtime, owner_uid=os.getuid(), owner_gid=os.getgid(), trusted_uid=os.getuid(), home=owner_home)
    assert not (runtime / "model.env").exists()
    SHELL.publish({**payload, "run_id": RUNS[1], "secret": "b" * 64}, root=root, directory=runtime,
                  owner_uid=os.getuid(), owner_gid=os.getgid(), trusted_uid=os.getuid(), home=owner_home)
    current_credential = (runtime / "model.env").read_text()
    assert RUNS[1] in current_credential and RUNS[0] not in current_credential and "a" * 64 not in current_credential
    assert "b" * 64 not in (owner_home / ".claude.json").read_text()
    expected = {key: value for key, value in next_scope.items() if key != "run_id"}
    expected["run_id_sha256"] = hashlib.sha256(RUNS[1].encode()).hexdigest()
    assert VERIFY.verify(expected, root=root, profile=profile, uid=os.getuid(), run=lambda *a, **k: SimpleNamespace(returncode=0))
    expected["run_id_sha256"] = hashlib.sha256(RUNS[0].encode()).hexdigest()
    assert not VERIFY.verify(expected, root=root, profile=profile, uid=os.getuid(), run=lambda *a, **k: SimpleNamespace(returncode=0))


def test_root_agent_and_owner_permissions_survive_the_whole_boot_journey():
    script = IMAGE.parent / "tests" / "fixtures" / "host_boot_ownership.py"
    command = [sys.executable, "-I", str(script)]
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            pytest.skip("root-owned filesystem fixture needs sudo")
        command = ["sudo", "-n", *command]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "passed" and receipt["boots"] == 3
    assert len(set(receipt["distinct_uids"])) == 3 and receipt["tamper_cases"] == 3
