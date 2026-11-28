"""Execute the actual root renewal helper against trusted local receipt files."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import uuid

import pytest

SPEC = importlib.util.spec_from_file_location("renew_crew_lease", Path(__file__).resolve().parents[1] / "image/renew_crew_lease.py")
HELPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HELPER)


@pytest.fixture
def host(tmp_path):
    tmp_path.chmod(0o750)
    authority = {"run_id": str(uuid.uuid4()), "tenant_id": "org", "user_id": "owner", "box_id": "box",
                 "instance_ref": "i-0123456789abcdef0", "lease_generation": 1, "lease_expires_at": 2000}
    path = tmp_path / "crew-host.json"
    path.write_text(json.dumps(authority))
    path.chmod(0o640)
    intent = {**{key: authority[key] for key in ("run_id", "tenant_id", "user_id", "box_id", "instance_ref")},
              "generation": 1, "id": str(uuid.uuid4()), "prepared_at": 1500, "from": 2000, "expires_at": 3000, "window_seconds": 1800}
    return tmp_path, authority, intent


def renew(host, **changes):
    root, _, intent = host
    return HELPER.renew({**intent, **changes}, root=root, now=changes.get("prepared_at", 1500), trusted_uid=os.getuid())


def test_two_monotonic_windows_and_retry_leave_base_bytes_unchanged(host):
    root, _, intent = host
    original = (root / "crew-host.json").read_bytes()
    first = renew(host)
    assert renew(host) == first
    second = renew(host, id=str(uuid.uuid4()), prepared_at=2500, **{"from": 3000}, expires_at=4000)
    assert second["expires_at"] == 4000
    assert json.loads((root / "crew-lease-renewal.json").read_text())["lease_expires_at"] == 4000
    with pytest.raises(ValueError, match="stale"):
        renew(host)
    assert (root / "crew-host.json").read_bytes() == original
    assert (root / "crew-lease-renewal.json").stat().st_mode & 0o777 == 0o640
    assert first["renewal_id"] == intent["id"]


def test_queued_old_run_cannot_extend_a_replaced_base(host):
    root, authority, _ = host
    renew(host)
    replacement = {**authority, "run_id": str(uuid.uuid4()), "lease_generation": 2}
    (root / "crew-host.json").write_text(json.dumps(replacement))
    before = (root / "crew-lease-renewal.json").read_bytes()
    with pytest.raises(ValueError, match="another host binding"):
        renew(host)
    assert (root / "crew-lease-renewal.json").read_bytes() == before
    # The new run may publish its own extension; the unrelated old overlay is ignored.
    assert renew(host, run_id=replacement["run_id"], generation=2)["generation"] == 2


@pytest.mark.parametrize("bad", ["symlink", "writable", "expired", "unbounded", "future", "different_owner"])
def test_untrusted_stale_and_unfunded_allowances_cannot_publish(host, bad):
    root, _, _ = host
    changes = {}
    if bad == "symlink":
        (root / "crew-host.json").rename(root / "elsewhere.json")
        (root / "crew-host.json").symlink_to(root / "elsewhere.json")
    if bad == "writable":
        (root / "crew-host.json").chmod(0o660)
    if bad == "expired":
        changes = {"prepared_at": 2000}
    if bad == "unbounded":
        changes = {"expires_at": 5000}
    if bad == "future":
        changes = {"window_seconds": 86401}
    if bad == "different_owner":
        changes = {"user_id": "other"}
    with pytest.raises((ValueError, OSError)):
        renew(host, **changes)
    assert not (root / "crew-lease-renewal.json").exists()


def test_atomic_publication_never_exposes_partial_json_to_concurrent_readers(host):
    root, _, _ = host
    def reader():
        observed = []
        for _ in range(2000):
            try:
                observed.append(json.loads((root / "crew-lease-renewal.json").read_bytes()))
            except FileNotFoundError:
                pass
        return observed
    with ThreadPoolExecutor(max_workers=5) as executor:
        readers = [executor.submit(reader) for _ in range(4)]
        for index in range(30):
            renew(host, id=str(uuid.uuid4()), prepared_at=1500 + index * 1000,
                  **{"from": 2000 + index * 1000}, expires_at=3000 + index * 1000)
        seen = [row for future in readers for row in future.result()]
    assert seen
    assert all(row["base_lease_expires_at"] == 2000 and row["lease_expires_at"] % 1000 == 0 for row in seen)
