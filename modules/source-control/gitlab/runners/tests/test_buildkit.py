"""Supply-chain and rootless worker admission checks, without host mutations."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import socket
import tarfile
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("host_buildkit", ROOT / "image/buildkit.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def archive(kind="regular", data=None):
    data = data or b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\x3e\x00" + b"\x00" * 44
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as bundle:
        entry = tarfile.TarInfo("bin/buildkitd")
        entry.size = len(data)
        if kind == "symlink":
            entry.type, entry.linkname, entry.size = tarfile.SYMTYPE, "/etc/passwd", 0
        bundle.addfile(entry, io.BytesIO(data))
        if kind == "duplicate":
            bundle.addfile(entry, io.BytesIO(data))
    return output.getvalue()


@pytest.mark.parametrize("kind", ["symlink", "duplicate", "checksum", "architecture"])
def test_rejects_substituted_or_ambiguous_archive_before_install(tmp_path, kind):
    raw = archive(kind, data=b"X" * 64 if kind == "architecture" else None)
    digest = "0" * 64 if kind == "checksum" else hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError):
        builder.unpack(raw, digest, {"bin/buildkitd": "buildkitd"}, tmp_path)
    assert not list(tmp_path.iterdir())


def test_only_selected_executable_is_written_and_existing_files_are_preserved(tmp_path):
    raw = archive()
    builder.unpack(raw, hashlib.sha256(raw).hexdigest(), {"bin/buildkitd": "buildkitd"}, tmp_path)
    installed = tmp_path / "buildkitd"
    assert installed.stat().st_mode & 0o777 == 0o555
    with pytest.raises(ValueError, match="already exists"):
        builder.unpack(raw, hashlib.sha256(raw).hexdigest(), {"bin/buildkitd": "buildkitd"}, tmp_path)
    assert installed.read_bytes().startswith(b"\x7fELF")


@pytest.mark.parametrize("corruption", [None, "missing", "changed"])
def test_staged_install_checks_original_pins_without_network(tmp_path, monkeypatch, corruption):
    raw = archive()
    digest = hashlib.sha256(raw).hexdigest()
    binary = b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\x3e\x00" + b"\x00" * 44
    slirp_digest = hashlib.sha256(binary).hexdigest()
    monkeypatch.setattr(builder, "PINS", [("https://example.invalid/buildkit", digest, {"bin/buildkitd": "buildkitd"})])
    monkeypatch.setattr(builder, "SLIRP_SHA256", slirp_digest)
    fetch = Mock(side_effect=[raw, binary])
    monkeypatch.setattr(builder, "fetch", fetch)
    archives = tmp_path / "archives"
    builder.stage(archives)
    assert fetch.call_count == 2
    monkeypatch.setattr(builder, "fetch", Mock(side_effect=AssertionError("private builder used network")))
    if corruption == "missing":
        (archives / digest).unlink()
    elif corruption == "changed":
        (archives / digest).chmod(0o600)
        (archives / digest).write_bytes(b"substituted")
    if corruption:
        with pytest.raises((ValueError, FileNotFoundError)):
            builder.download(tmp_path / "bin", archives)
        assert not list((tmp_path / "bin").iterdir())
    else:
        builder.download(tmp_path / "bin", archives)
        assert (tmp_path / "bin/buildkitd").read_bytes() == binary
        assert (tmp_path / "bin/slirp4netns").read_bytes() == binary


@pytest.mark.parametrize("row", ["other:999999:2", "other:1000000:65536", "other:1065535:1", "adp-buildkit:100000:65536"])
def test_subordinate_identity_collision_refuses_install(row):
    with pytest.raises(ValueError, match="overlap"):
        builder.subid_available(row)


def test_adjacent_subordinate_identity_ranges_are_allowed():
    builder.subid_available("other:100000:65536\nleft:999999:1\nright:1065536:65536\n")


def worker():
    return {"id": "worker", "labels": {
        "org.mobyproject.buildkit.worker.executor": "oci",
        "org.mobyproject.buildkit.worker.snapshotter": "native",
        "org.mobyproject.buildkit.worker.oci.process-mode": "sandbox",
    }}


def test_readiness_checks_real_socket_then_opens_only_socket_permissions(tmp_path, monkeypatch):
    path = tmp_path / "buildkitd.sock"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        monkeypatch.setattr(builder, "UID", path.stat().st_uid)
        monkeypatch.setattr(builder, "SOCKET", path)
        run = Mock(return_value=Mock(returncode=0, stdout=json.dumps([worker()])))
        monkeypatch.setattr(builder.subprocess, "run", run)
        builder.ready()
        assert path.stat().st_mode & 0o777 == 0o666
        assert run.call_args.args[0][1:3] == ["--addr", "unix://" + str(path)]


@pytest.mark.parametrize("change", ["executor", "snapshotter", "oci.process-mode", "count", "socket"])
def test_unsafe_worker_never_opens_socket(tmp_path, monkeypatch, change):
    path = tmp_path / "buildkitd.sock"
    path.touch(mode=0o600)
    rows = [worker()]
    if change == "count":
        rows.append(worker())
    elif change != "socket":
        rows[0]["labels"]["org.mobyproject.buildkit.worker." + change] = "unsafe"
    monkeypatch.setattr(builder, "UID", path.stat().st_uid)
    monkeypatch.setattr(builder, "SOCKET", path)
    monkeypatch.setattr(builder.subprocess, "run", Mock(return_value=Mock(returncode=0, stdout=json.dumps(rows))))
    with pytest.raises(ValueError):
        builder.ready()
    assert path.stat().st_mode & 0o777 == 0o600
