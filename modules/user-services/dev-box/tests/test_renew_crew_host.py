"""The lease extension is scoped to one ready host and never revives an expired run."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "image" / "renew_crew_host.py"
SPEC = importlib.util.spec_from_file_location("renew_crew_host", MODULE)
RENEW = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RENEW)


def test_renew_current_host_without_replacing_run_or_generation(tmp_path):
    run_id = "example-run"
    digest = hashlib.sha256(run_id.encode()).hexdigest()
    authority = {"run_id": run_id, "lease_generation": 2, "lease_expires_at": 150,
                 "tenant_id": "tenant", "user_id": "owner", "box_id": "box", "instance_ref": "i-owned",
                 "private_ip": "10.0.0.3", "profile_revision": "crew-r1", "restore_manifest_version": 7}
    for name, value in (("crew-host.json", authority), ("crew-ready", authority)):
        (tmp_path / name).write_text(json.dumps(value))
        (tmp_path / name).chmod(0o640)
    RENEW.renew(digest, 2, 200, root=tmp_path, uid=os.getuid(), now=100)
    assert json.loads((tmp_path / "crew-host.json").read_text()) == {**authority, "lease_expires_at": 200}
    assert (tmp_path / "crew-host.json").stat().st_mode & 0o777 == 0o640
    RENEW.renew(digest, 2, 200, root=tmp_path, uid=os.getuid(), now=101)
    for changed in (("0" * 64, 2, 300), (digest, 3, 300), (digest, 2, 800)):
        with pytest.raises(ValueError):
            RENEW.renew(*changed, root=tmp_path, uid=os.getuid(), now=100)
    assert json.loads((tmp_path / "crew-host.json").read_text())["lease_expires_at"] == 200
    with pytest.raises(ValueError, match="lease changed"):
        RENEW.renew(digest, 2, 300, root=tmp_path, uid=os.getuid(), now=200)


def test_renew_refuses_mismatched_or_untrusted_ready_receipt(tmp_path):
    authority = {"run_id": "one", "lease_generation": 1, "lease_expires_at": 150}
    for name in ("crew-host.json", "crew-ready"):
        (tmp_path / name).write_text(json.dumps(authority))
        (tmp_path / name).chmod(0o640)
    digest = hashlib.sha256(b"one").hexdigest()
    ready = tmp_path / "crew-ready"
    ready.write_text(json.dumps({**authority, "run_id": "two"}))
    with pytest.raises(ValueError, match="lease changed"):
        RENEW.renew(digest, 1, 180, root=tmp_path, uid=os.getuid(), now=100)
    ready.unlink()
    ready.symlink_to(tmp_path / "crew-host.json")
    with pytest.raises(OSError):
        RENEW.renew(digest, 1, 180, root=tmp_path, uid=os.getuid(), now=100)
    assert json.loads((tmp_path / "crew-host.json").read_text()) == authority
