"""Restore a selected Crew checkpoint before publishing a scoped host receipt."""

# The guest runs these helpers on AL2023's system Python (3.9) from systemd units and the
# controller's SSM commands; keep `X | None` annotations lazy so they never evaluate there.
from __future__ import annotations


import hashlib
import json
import os
import pwd
import re
import ssl
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from crew_checkpoint import InvalidCheckpoint, restore_empty_mount


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _trusted_directory(path: Path, uid: int) -> None:
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022:
        raise InvalidCheckpoint("untrusted Crew host directory")


def _publish(path: Path, value: dict, uid: int, group_id: int | None = None) -> None:
    _trusted_directory(path.parent, uid)
    if path.exists() or path.is_symlink():
        raise InvalidCheckpoint("Crew host receipt already exists")
    descriptor, pending = tempfile.mkstemp(prefix=".crew-receipt-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as destination:
            if group_id is not None and os.fstat(destination.fileno()).st_gid != group_id:
                os.fchown(destination.fileno(), uid, group_id)
            os.fchmod(destination.fileno(), 0o640 if group_id is not None else 0o600)
            json.dump(value, destination, sort_keys=True)
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(pending, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(pending).unlink(missing_ok=True)


def _trusted_file(path: Path, uid: int) -> bytes:
    _trusted_directory(path.parent, uid)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        entry = os.fstat(descriptor)
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022 or entry.st_size > 16384:
            raise InvalidCheckpoint("untrusted Crew host file")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            return source.read()
    finally:
        os.close(descriptor)


def _fetch_versioned(objects: dict, bucket: str, key: str, version: str, *, opener) -> bytes:
    matches = [item for item in objects.values() if (item.get("bucket"), item.get("key"), item.get("version_id")) ==
               (bucket, key, version)]
    if len(matches) != 1:
        raise InvalidCheckpoint("unrecognized restore object")
    item = matches[0]
    target = urlsplit(item.get("url", ""))
    size = item.get("size")
    limit = 1024 * 1024 if item is objects["manifest"] else 512 * 1024 * 1024
    if (target.scheme != "https" or not target.netloc or target.username or target.password
            or target.fragment or not target.query or target.hostname is None
            or not (target.hostname.endswith(".amazonaws.com") or target.hostname.endswith(".amazonaws.com.cn"))
            or type(size) is not int or not 0 < size <= limit
            or not re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", ""))):
        raise InvalidCheckpoint("invalid restore object grant")
    with opener.open(Request(item["url"], method="GET"), timeout=60) as response:
        if response.headers.get("x-amz-version-id") != version:
            raise InvalidCheckpoint("restore version mismatch")
        content = response.read(size + 1)
    if len(content) != size or hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise InvalidCheckpoint("restore checksum mismatch")
    return content


def restore_host(scope: dict, grant: dict, *, home: Path = Path("/mnt/crew"), root: Path = Path("/run/adp"),
                 uid: int = 0, agent_uid: int | None = None, agent_gid: int | None = None,
                 opener=None, run=subprocess.run, configure=None) -> None:
    fields = ("run_id", "tenant_id", "user_id", "box_id", "instance_ref", "private_ip",
              "profile_revision", "lease_generation", "restore_manifest_version")
    if (set(scope) != set(fields) | {"checkpoint_id", "manifest_sha256"}
            or any(not isinstance(scope[field], str) or not scope[field] for field in fields[:7])
            or type(scope["lease_generation"]) is not int or scope["lease_generation"] < 1
            or type(scope["restore_manifest_version"]) is not int):
        raise InvalidCheckpoint("invalid host restore scope")
    # A first host has nothing to restore (#8171): a fresh scope carries no checkpoint pins,
    # manifest version 0 and no grant, and starts Crew on an empty, owner-scoped home.
    fresh = scope["checkpoint_id"] is None
    if fresh:
        if scope["manifest_sha256"] is not None or scope["restore_manifest_version"] != 0 or grant is not None:
            raise InvalidCheckpoint("invalid fresh host scope")
    elif (grant is None or scope["restore_manifest_version"] < 1
            or not isinstance(scope["checkpoint_id"], str) or not scope["checkpoint_id"]
            or not isinstance(scope["manifest_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", scope["manifest_sha256"])):
        raise InvalidCheckpoint("invalid host restore scope")
    _trusted_directory(root, uid)
    _trusted_directory(home, uid)
    authority = json.loads(_trusted_file(root / "crew-host.json", uid))
    model = json.loads(_trusted_file(root / "crew-model.json", uid))
    client_ca = _trusted_file(root / "crew-host" / "client-ca.pem", uid).decode("ascii")
    try:
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(client_ca)).hexdigest()
    except ValueError as error:
        raise InvalidCheckpoint("invalid gateway client certificate") from error
    if (any(authority.get(field) != scope[field] for field in fields)
            or authority.get("gateway_fingerprint") != fingerprint
            or model.get("run_id") != scope["run_id"]
            or model.get("lease_generation") != scope["lease_generation"]):
        raise InvalidCheckpoint("host trust or model authority differs from restore scope")
    if any(home.iterdir()) or any((root / name).exists() or (root / name).is_symlink()
                               for name in ("crew-ready", "crew-restore.json")):
        raise InvalidCheckpoint("host restore requires an empty, unready box")
    if not fresh:
        if (grant.get("id") != scope["checkpoint_id"] or grant.get("crew_version") != "0.8.0"
                or grant.get("schema_version") != 1 or grant.get("manifest_version") != scope["restore_manifest_version"]
                or not isinstance(grant.get("restore_token"), str) or len(grant["restore_token"]) < 32):
            raise InvalidCheckpoint("incompatible host restore grant")
        objects = grant.get("objects")
        if (not isinstance(objects, dict) or set(objects) != {"archive", "manifest"}
                or any(not isinstance(item, dict) for item in objects.values())
                or objects["manifest"].get("sha256") != scope["manifest_sha256"]):
            raise InvalidCheckpoint("host restore pin differs from selected checkpoint")
    if opener is None:
        opener = build_opener(NoRedirect, ProxyHandler({}))

    if agent_uid is None:
        agent = pwd.getpwnam("agent")
        agent_uid, agent_gid = agent.pw_uid, agent.pw_gid
    if agent_gid is None:
        raise InvalidCheckpoint("Crew agent group unavailable")

    if not fresh:
        restore_empty_mount(home, objects, lambda bucket, key, version: _fetch_versioned(
            objects, bucket, key, version, opener=opener))
    for directory, folders, files in os.walk(home, followlinks=False):
        for name in folders + files:
            entry = Path(directory) / name
            details = entry.lstat()
            if not (stat.S_ISDIR(details.st_mode) or stat.S_ISREG(details.st_mode)):
                raise InvalidCheckpoint("unsafe restored Crew entry")
            os.chown(entry, agent_uid, agent_gid)
        os.chown(directory, agent_uid, agent_gid)
    if configure is not None:
        configure(home)
    _publish(root / "crew-restore.json", {"checkpoint_id": scope["checkpoint_id"],
                                        "manifest_sha256": scope["manifest_sha256"]}, uid)
    ready = {field: scope[field] for field in fields}
    _publish(root / "crew-ready", ready, uid, agent_gid)
    try:
        run(["systemctl", "start", "adp-crew.service"], check=True)
        run(["systemctl", "start", "adp-crew-host.service"], check=True)
    except Exception:
        (root / "crew-ready").unlink(missing_ok=True)
        run(["systemctl", "stop", "adp-crew-host.service"], check=False)
        run(["systemctl", "stop", "adp-crew.service"], check=False)
        raise


def main() -> None:
    if os.geteuid() != 0:
        raise SystemExit(1)
    payload = sys.stdin.buffer.read(65_537)
    if len(payload) > 65_536:
        raise SystemExit(1)
    request = json.loads(payload)
    if set(request) != {"scope", "grant", "model_id"} or not isinstance(request["model_id"], str) or not re.fullmatch(
        r"[A-Za-z0-9_.:-]{1,256}", request["model_id"]
    ):
        raise SystemExit(1)

    def configure(_home):
        subprocess.run([
            "runuser", "-u", "agent", "--", "/opt/adp/crew/current/host/node",
            "/opt/adp/crew/current/host/crew-host-bootstrap.js", "--configure", request["model_id"],
        ], check=True, capture_output=True)

    restore_host(request["scope"], request["grant"], configure=configure)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f"Crew host restore refused: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
