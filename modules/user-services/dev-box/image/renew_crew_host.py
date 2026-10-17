"""Extend only the current, root-owned host authority after registry renewal."""

# The guest runs these helpers on AL2023's system Python (3.9) from systemd units and the
# controller's SSM commands; keep `X | None` annotations lazy so they never evaluate there.
from __future__ import annotations


import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path


def _read(path: Path, uid: int) -> tuple[dict, os.stat_result]:
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != uid or parent.st_mode & 0o022:
        raise ValueError("untrusted Crew host directory")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        observed = os.fstat(descriptor)
        if not stat.S_ISREG(observed.st_mode) or observed.st_uid != uid or observed.st_mode & 0o027:
            raise ValueError("untrusted Crew host authority")
        with os.fdopen(descriptor, "r", closefd=False) as source:
            value = json.load(source)
        if not isinstance(value, dict):
            raise TypeError("invalid Crew host authority")
        return value, observed
    finally:
        os.close(descriptor)


def renew(run_sha256: str, generation: int, expires_at: int, *, root=Path("/run/adp"),
          uid=0, now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    if not isinstance(run_sha256, str) or type(generation) is not int or type(expires_at) is not int:
        raise TypeError("invalid Crew lease renewal")
    if (not re.fullmatch(r"[0-9a-f]{64}", run_sha256) or generation < 1
            or not now < expires_at <= now + 600):
        raise ValueError("invalid Crew lease renewal")
    authority, observed = _read(root / "crew-host.json", uid)
    ready, _ = _read(root / "crew-ready", uid)
    run_id = authority.get("run_id")
    if (not isinstance(run_id, str) or hashlib.sha256(run_id.encode()).hexdigest() != run_sha256
            or authority.get("lease_generation") != generation
            or ready.get("run_id") != run_id or ready.get("lease_generation") != generation
            or type(authority.get("lease_expires_at")) is not int
            or authority["lease_expires_at"] <= now
            or any(ready.get(field) != authority.get(field) for field in (
                "tenant_id", "user_id", "box_id", "instance_ref", "private_ip", "profile_revision",
                "restore_manifest_version"))):
        raise ValueError("Crew host lease changed")
    if expires_at <= authority["lease_expires_at"]:
        return
    authority["lease_expires_at"] = expires_at
    descriptor, pending = tempfile.mkstemp(prefix=".crew-lease-", dir=root)
    try:
        with os.fdopen(descriptor, "w") as destination:
            os.fchown(destination.fileno(), uid, observed.st_gid)
            os.fchmod(destination.fileno(), stat.S_IMODE(observed.st_mode))
            json.dump(authority, destination, sort_keys=True)
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(pending, root / "crew-host.json")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(pending).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-sha256", required=True)
    parser.add_argument("--generation", required=True, type=int)
    parser.add_argument("--expires-at", required=True, type=int)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit(1)
    renew(args.run_sha256, args.generation, args.expires_at)
    print("crew-lease-ok")


if __name__ == "__main__":
    main()
