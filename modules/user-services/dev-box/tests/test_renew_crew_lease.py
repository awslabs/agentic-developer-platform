"""Execute the actual root renewal helper against trusted local receipt files."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
from threading import Barrier, Event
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
    # Every round starts with all readers sampling and ends only after every
    # reader sees the newly published receipt. A fast reader cannot finish its
    # lifetime before a scheduled writer starts, as a fixed iteration count can.
    start, sampled, finish = (Barrier(5, timeout=30) for _ in range(3))
    published, aborted = Event(), Event()
    path = root / "crew-lease-renewal.json"

    def abort():
        aborted.set()
        published.set()
        for barrier in (start, sampled, finish):
            barrier.abort()

    def observe():
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            return None  # Only before the first atomic publication.

    def reader():
        observed = []
        try:
            for index in range(30):
                start.wait()
                prior = observe()
                assert (prior is None) == (index == 0)
                sampled.wait()  # The writer cannot begin until all readers sampled.
                while not published.is_set() and not aborted.is_set():
                    row = observe()
                    if row is not None:
                        observed.append(row)
                if aborted.is_set():
                    return observed
                row = observe()
                assert row is not None and row["lease_expires_at"] == 3000 + index * 1000
                observed.append(row)
                finish.wait()
            return observed
        except BaseException:
            abort()
            raise  # Malformed/partial JSON must fail; only initial absence is allowed.

    with ThreadPoolExecutor(max_workers=4) as executor:
        readers = [executor.submit(reader) for _ in range(4)]
        try:
            for index in range(30):
                published.clear()
                start.wait()
                sampled.wait()
                renew(host, id=str(uuid.uuid4()), prepared_at=1500 + index * 1000,
                      **{"from": 2000 + index * 1000}, expires_at=3000 + index * 1000)
                published.set()
                finish.wait()
            observations = [future.result() for future in readers]
        finally:
            abort()  # Release all waiters on a writer/assertion failure, too.
    expected = {3000 + index * 1000 for index in range(30)}
    assert all({row["lease_expires_at"] for row in rows} == expected for rows in observations)
    assert all(row["base_lease_expires_at"] == 2000 for rows in observations for row in rows)
