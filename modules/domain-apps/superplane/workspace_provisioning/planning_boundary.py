"""Bounded retained preparation evidence; never an absence claim about AWS."""

import hashlib
import json
import os
import stat
from pathlib import Path


def snapshot(directory):
    directory = Path(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("retained preparation root ownership differs")
    entries = {}
    total = 0
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        name = str(path.relative_to(directory))
        if len(entries) >= 2048 or info.st_uid != os.getuid():
            raise ValueError("retained preparation ownership or size differs")
        if stat.S_ISDIR(info.st_mode):
            entries[name] = {"kind": "directory"}
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            total += info.st_size
            if total > 32 << 20:
                raise ValueError("retained preparation exceeds inspection bound")
            entries[name] = {
                "kind": "file",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        else:
            raise ValueError("retained preparation contains an unsafe entry")
    return entries


def verify_pre_init(entries, source):
    """Exact source, one variables file, empty review, no initialized backend/plan."""
    source = Path(source)
    expected = {}
    files = [
        p
        for p in source.iterdir()
        if p.is_file()
        and (p.suffix in {".tf", ".json"} or p.name == ".terraform.lock.hcl")
    ]
    files += [
        p
        for p in (source / "scripts").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    ]
    for path in files:
        expected["module/" + str(path.relative_to(source))] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    if (
        not expected
        or entries.get("review") != {"kind": "directory"}
        or entries.get("workspace.tfvars.json", {}).get("kind") != "file"
    ):
        raise ValueError("initial preparation boundary unavailable")
    for name, entry in entries.items():
        if name in {".aws", ".aws/cli", ".aws/cli/cache", ".terraform.d"} and entry == {
            "kind": "directory"
        }:
            continue
        if (
            name
            in {
                ".aws/cli/cache/session.db",
                ".terraform.d/checkpoint_cache",
                ".terraform.d/checkpoint_signature",
            }
            and entry.get("kind") == "file"
        ):
            continue
        if name in {"module", "review", "workspace.tfvars.json"}:
            continue
        if name in expected:
            if entry != {"kind": "file", "sha256": expected[name]}:
                raise ValueError("retained module source differs")
        elif (
            name == "module/scripts" or name.startswith("module/scripts/")
        ) and entry == {"kind": "directory"}:
            continue
        elif (
            name.startswith("module/scripts/")
            and "/__pycache__/" in name
            and name.endswith(".pyc")
        ):
            continue
        else:
            raise ValueError("planning/backend output prevents pre-init recovery")
    if any(
        entries.get(name) != {"kind": "file", "sha256": value}
        for name, value in expected.items()
    ):
        raise ValueError("retained module source incomplete")
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def archive_preparation(root, identity, receipt):
    """Preserve exact inspected bytes under the immutable recovery receipt's key."""
    proof = json.loads(receipt["proof"])
    boundary = proof.get("preparation_boundary")
    if boundary is None:
        return
    if boundary.get("kind") != "before-terraform-init-v1":
        raise ValueError("unsupported retained preparation boundary")
    name = hashlib.sha256(
        json.dumps(list(identity), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    private = Path(root) / ("superplane-worker-" + str(os.getuid()))
    if private.is_symlink() or private.stat().st_uid != os.getuid():
        raise ValueError("original private state ownership differs")
    source = private / name
    if (
        source.is_symlink()
        or not source.is_dir()
        or snapshot(source) != boundary["entries"]
    ):
        raise ValueError("retained preparation changed after owner inspection")
    suffix = hashlib.sha256(receipt["reauthorization_id"].encode()).hexdigest()
    destination = private / (name + ".recovered-" + suffix)
    if destination.exists() or destination.is_symlink():
        raise ValueError("retained preparation already archived")
    # Kubelet fsGroup staging may have added group access. Tighten only this
    # worker-owned private directory; never chown or relax the shared volume.
    private.chmod(0o700)
    source.chmod(0o700)
    source.rename(destination)
