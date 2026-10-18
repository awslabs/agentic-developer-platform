"""The box does not claim readiness without a matching, verified restore."""

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from types import SimpleNamespace
from pathlib import Path

import pytest

IMAGE = Path(__file__).resolve().parents[1] / "image"
sys.path.insert(0, str(IMAGE.parents[2] / "agent-factory" / "agent" / "scripts"))
SPEC = importlib.util.spec_from_file_location("restore_crew_host", IMAGE / "restore_crew_host.py")
RESTORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RESTORE)
VERIFY_SPEC = importlib.util.spec_from_file_location("verify_restored_crew_host", IMAGE / "verify_crew_ready.py")
VERIFY = importlib.util.module_from_spec(VERIFY_SPEC)
VERIFY_SPEC.loader.exec_module(VERIFY)


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "run"
    root.mkdir(mode=0o700)
    trust = root / "crew-host"
    trust.mkdir(mode=0o700)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    certificate = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=test-client", "-keyout", str(key), "-out", str(certificate)],
                   capture_output=True, check=True)
    pem = certificate.read_text()
    (trust / "client-ca.pem").write_text(pem)
    scope = {"run_id": "example-run", "tenant_id": "tenant", "user_id": "owner", "box_id": "box",
             "instance_ref": "i-11111111", "private_ip": "10.2.3.4", "profile_revision": "revision",
             "lease_generation": 2, "restore_manifest_version": 7, "checkpoint_id": "checkpoint",
             "manifest_sha256": ""}
    authority = {name: value for name, value in scope.items() if name not in ("checkpoint_id", "manifest_sha256")}
    authority["gateway_fingerprint"] = hashlib.sha256(RESTORE.ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    (root / "crew-host.json").write_text(json.dumps(authority))
    (root / "crew-model.json").write_text(json.dumps({"run_id": scope["run_id"], "lease_generation": 2}))
    archive_stream = io.BytesIO()
    with tarfile.open(fileobj=archive_stream, mode="w") as archive:
        content = b"verified Crew state"
        entry = tarfile.TarInfo("memory.db")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    archived = archive_stream.getvalue()
    manifest = json.dumps({"format": 1, "crew_version": "0.8.0", "archive_sha256": hashlib.sha256(archived).hexdigest(),
                           "files": {"memory.db": {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}}}).encode()
    scope["manifest_sha256"] = hashlib.sha256(manifest).hexdigest()
    objects = {label: {"bucket": "example-bucket", "key": label, "version_id": "version-1",
                       "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                       "url": f"https://example-bucket.s3.amazonaws.com/{label}?versionId=version-1"}
               for label, data in (("archive", archived), ("manifest", manifest))}
    grant = {"id": "checkpoint", "crew_version": "0.8.0", "schema_version": 1,
             "manifest_version": 7, "restore_token": "a" * 32, "objects": objects}

    class Responses:
        def open(self, request, timeout):
            assert timeout == 60
            name = request.full_url.split("?", 1)[0].split("/")[-1]
            if name not in ("archive", "manifest"):
                raise ValueError("unrecognized restore object")
            return Response(archived if name == "archive" else manifest)

    class Response:
        def __init__(self, content):
            self.content = content
            self.headers = {"x-amz-version-id": "version-1"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, length):
            return self.content[:length]

    return root, home, scope, grant, Responses()


def invoke(host, **options):
    root, home, scope, grant, opener = host
    commands = []

    def service(command, *, check):
        commands.append(command)
        if options.get("fail_start") and command == ["systemctl", "start", "adp-crew-host.service"]:
            raise subprocess.CalledProcessError(1, command)

    RESTORE.restore_host(scope, grant, root=root, home=home, uid=os.getuid(),
                         agent_uid=os.getuid(), agent_gid=os.getgid(), opener=opener, run=service)
    return commands


def test_verified_exact_version_writes_root_owned_scope_and_starts_services(host):
    root, home, scope, _, _ = host
    assert invoke(host) == [["systemctl", "start", "adp-crew.service"],
                            ["systemctl", "start", "adp-crew-host.service"]]
    assert (home / "memory.db").read_bytes() == b"verified Crew state"
    assert json.loads((root / "crew-ready").read_text())["lease_generation"] == 2
    assert json.loads((root / "crew-restore.json").read_text()) == {
        "checkpoint_id": scope["checkpoint_id"], "manifest_sha256": scope["manifest_sha256"]}
    assert (root / "crew-ready").stat().st_mode & 0o777 == 0o640
    profile = root / "profile.json"
    profile.write_text(json.dumps({"revision": scope["profile_revision"]}))
    expected = {field: value for field, value in scope.items() if field != "run_id"}
    expected["run_id_sha256"] = hashlib.sha256(scope["run_id"].encode()).hexdigest()
    active = lambda *_args, **_kwargs: SimpleNamespace(returncode=0)
    assert VERIFY.verify(expected, root=root, profile=profile, uid=os.getuid(), run=active)
    expected["run_id_sha256"] = hashlib.sha256(b"retired-run").hexdigest()
    assert not VERIFY.verify(expected, root=root, profile=profile, uid=os.getuid(), run=active)


def test_model_configuration_precedes_readiness_and_failed_configuration_keeps_host_fenced(host):
    root, home, scope, grant, opener = host

    def configure(mount):
        assert mount == home and (home / "memory.db").read_bytes() == b"verified Crew state"
        assert not (root / "crew-ready").exists()
        raise ValueError("model profile cannot start")

    with pytest.raises(ValueError, match="model profile"):
        RESTORE.restore_host(scope, grant, root=root, home=home, uid=os.getuid(),
                             agent_uid=os.getuid(), agent_gid=os.getgid(), opener=opener, configure=configure)
    assert not (root / "crew-ready").exists()


@pytest.mark.parametrize("change", ["manifest", "generation", "client_cert", "existing_home", "symlink"])
def test_stale_or_untrusted_host_never_claims_readiness(host, change):
    root, home, scope, grant, _ = host
    if change == "manifest":
        grant["objects"]["manifest"]["sha256"] = "0" * 64
    elif change == "generation":
        scope["lease_generation"] = 3
    elif change == "client_cert":
        data = json.loads((root / "crew-host.json").read_text())
        data["gateway_fingerprint"] = "0" * 64
        (root / "crew-host.json").write_text(json.dumps(data))
    elif change == "existing_home":
        (home / "memory.db").write_bytes(b"old")
    else:
        (root / "crew-restore.json").symlink_to(root / "crew-host.json")
    with pytest.raises((ValueError, OSError)):
        invoke(host)
    assert not (root / "crew-ready").exists()


def test_failed_service_start_retracts_readiness(host):
    with pytest.raises(subprocess.CalledProcessError):
        invoke(host, fail_start=True)
    assert not (host[0] / "crew-ready").exists()


def _fresh(host):
    root, home, scope, _grant, opener = host
    fresh = {**scope, "checkpoint_id": None, "manifest_sha256": None, "restore_manifest_version": 0}
    for name in ("crew-host.json",):
        authority = json.loads((root / name).read_text())
        authority["restore_manifest_version"] = 0
        (root / name).write_text(json.dumps(authority))
    return root, home, fresh, opener


def test_fresh_first_host_starts_on_an_empty_owner_home_without_a_grant(host):
    """A first host (#8171) has nothing to restore: no grant, no fetch, receipts pin nothing."""
    root, home, scope, opener = _fresh(host)
    commands = []

    class NoFetch:
        def open(self, *_args, **_kwargs):
            raise AssertionError("a fresh host must not fetch checkpoint objects")

    configured = []
    RESTORE.restore_host(scope, None, root=root, home=home, uid=os.getuid(), agent_uid=os.getuid(), agent_gid=os.getgid(),
                         opener=NoFetch(), run=lambda command, *, check: commands.append(command), configure=configured.append)
    assert commands == [["systemctl", "start", "adp-crew.service"], ["systemctl", "start", "adp-crew-host.service"]]
    assert configured == [home] and list(home.iterdir()) == []
    assert json.loads((root / "crew-restore.json").read_text()) == {"checkpoint_id": None, "manifest_sha256": None}
    ready = json.loads((root / "crew-ready").read_text())
    assert ready["restore_manifest_version"] == 0 and ready["lease_generation"] == 2
    profile = root / "profile.json"
    profile.write_text(json.dumps({"revision": scope["profile_revision"]}))
    expected = {field: value for field, value in scope.items() if field != "run_id"}
    expected["run_id_sha256"] = hashlib.sha256(scope["run_id"].encode()).hexdigest()

    def active(*_args, **_kwargs):
        return SimpleNamespace(returncode=0)

    assert VERIFY.verify(expected, root=root, profile=profile, uid=os.getuid(), run=active)
    assert not VERIFY.verify({**expected, "restore_manifest_version": 7, "checkpoint_id": "checkpoint", "manifest_sha256": "a" * 64},
                             root=root, profile=profile, uid=os.getuid(), run=active)


@pytest.mark.parametrize("change", ["grant_with_fresh_scope", "fresh_scope_with_version", "pinned_scope_without_grant", "existing_home"])
def test_fresh_host_refuses_mixed_pins_and_occupied_homes(host, change):
    root, home, fresh, opener = _fresh(host)
    _root, _home, pinned, grant, _opener = host
    scope, given = fresh, None
    if change == "grant_with_fresh_scope":
        given = grant
    elif change == "fresh_scope_with_version":
        scope = {**fresh, "restore_manifest_version": 7}
    elif change == "pinned_scope_without_grant":
        scope = pinned
    else:
        (home / "memory.db").write_bytes(b"old")
    with pytest.raises(ValueError):
        RESTORE.restore_host(scope, given, root=root, home=home, uid=os.getuid(), agent_uid=os.getuid(), agent_gid=os.getgid(),
                             opener=opener, run=lambda *_args, **_kwargs: None)
    assert not (root / "crew-ready").exists() and not (root / "crew-restore.json").exists()
