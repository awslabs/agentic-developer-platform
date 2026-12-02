"""Root-only, same-binding lease propagation from the controller's durable allowance."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import uuid


def read_trusted(path, uid):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022 or info.st_size > 16384:
            raise ValueError("Untrusted host authority receipt")
        return json.loads(os.read(descriptor, 16385)), info
    finally:
        os.close(descriptor)


def renew(intent, *, root=Path("/run/adp"), now=None, trusted_uid=0):
    now = int(time.time()) if now is None else now
    if str(uuid.UUID(intent["id"])) != intent["id"]:
        raise ValueError("Invalid renewal identity")
    for field in ("prepared_at", "from", "expires_at", "window_seconds", "generation"):
        if type(intent.get(field)) is not int:
            raise ValueError("Invalid bounded lease allowance")
    if (not 60 <= intent["window_seconds"] <= 86400 or intent["prepared_at"] > now + 5
            or not intent["prepared_at"] < intent["from"] < intent["expires_at"]
            or intent["expires_at"] > intent["prepared_at"] + intent["window_seconds"]):
        raise ValueError("Lease allowance exceeds its paid window")
    directory = root.stat()
    if root.is_symlink() or directory.st_uid != trusted_uid or directory.st_mode & 0o022:
        raise ValueError("Untrusted host authority directory")
    path = root / "crew-host.json"
    renewal_path = root / "crew-lease-renewal.json"
    descriptor = os.open(root / ".crew-lease-renewal.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != trusted_uid or info.st_mode & 0o077:
            raise ValueError("Untrusted host renewal lock")
        authority, authority_info = read_trusted(path, trusted_uid)
        fields = {"run_id": "run_id", "box_id": "box_id", "tenant_id": "tenant_id", "user_id": "user_id",
                  "instance_ref": "instance_ref", "generation": "lease_generation"}
        if any(not intent.get(key) or authority.get(value) != intent[key] for key, value in fields.items()):
            raise ValueError("Lease allowance belongs to another host binding")
        previous = authority.get("lease_expires_at")
        if type(previous) is not int or previous <= 0:
            raise ValueError("Invalid original host lease")
        extension = {value: authority[value] for value in fields.values()}
        extension.update(base_lease_expires_at=previous, lease_expires_at=intent["expires_at"], renewal_id=intent["id"])
        try:
            prior, _ = read_trusted(renewal_path, trusted_uid)
        except FileNotFoundError:
            prior = None
        if prior and all(prior.get(key) == extension[key] for key in (*fields.values(), "base_lease_expires_at")):
            if type(prior.get("lease_expires_at")) is not int:
                raise ValueError("Invalid previous lease extension")
            previous = max(previous, prior["lease_expires_at"])
        if previous != intent["expires_at"]:
            if previous != intent["from"] or now >= previous:
                raise ValueError("Lease allowance is stale or the host lease expired")
            # Publish an atomic, separate root receipt. Readers require its exact
            # original binding, so a late old command cannot renew a new host/run.
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=root, prefix=".lease-", delete=False) as stream:
                    temporary = Path(stream.name)
                    os.fchown(stream.fileno(), trusted_uid, authority_info.st_gid)
                    os.fchmod(stream.fileno(), 0o640)
                    stream.write(json.dumps(extension, sort_keys=True).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                current, _ = read_trusted(path, trusted_uid)
                if current != authority:
                    raise ValueError("Host authority changed")
                os.replace(temporary, renewal_path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return {"renewal_id": intent["id"], "run_id_sha256": hashlib.sha256(intent["run_id"].encode()).hexdigest(),
                "generation": intent["generation"], "expires_at": intent["expires_at"]}
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--renewal-json", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Lease propagation requires the controller's root execution path")
    try:
        print(json.dumps(renew(json.loads(args.renewal_json)), sort_keys=True))
    except (ValueError, KeyError, OSError):
        parser.exit(1, "Crew host lease propagation refused\n")


if __name__ == "__main__":
    main()
