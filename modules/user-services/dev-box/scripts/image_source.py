#!/usr/bin/env python3
"""Compare the committed guest build inputs with a verified published Crew AMI.

The image and bundle builds verify the same digest from their source archive.
No deployment overlays, credentials, or gateway server sources enter it.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile

TAG = "adp:guest-source-sha256"
MODULE = "modules/user-services/dev-box"
AGENT = "modules/agent-factory/agent"
# These are the inputs consumed by the two Packer templates and the bundle
# builder. Keep entire source/asset directories so newly imported files count.
INPUTS = (
    f"{MODULE}/image",
    f"{MODULE}/scripts/build-dev-box-image.sh",
    f"{MODULE}/scripts/build-crew-bundle.sh",
    f"{MODULE}/scripts/crew_bundle.py",
    f"{MODULE}/scripts/image_source.py",
    f"{AGENT}/package.json", f"{AGENT}/package-lock.json", f"{AGENT}/tsconfig.json",
    f"{AGENT}/src", f"{AGENT}/host", f"{AGENT}/kirocrew-clients",
    f"{AGENT}/scripts/crew_checkpoint.py",
    "modules/agent-factory/agent-worker-image/adp_cred/devbox.py",
    "modules/gateway/cli",
    "modules/gateway/scripts/build-skills-archive.sh",
    "modules/agent-factory/skills",
    "modules/agent-factory/rules",
)


def fingerprint(entries):
    """Names, Git file modes and bytes; archive dates and checkout paths do not count."""
    if any(not any(name == root or name.startswith(root + "/") for name in entries) for root in INPUTS):
        raise ValueError("guest build source is incomplete")
    pins = entries.get(f"{MODULE}/image/crew-bundle.pins", (None, b""))[1].decode()
    for key, expected in (("AGENT_DIR", AGENT), ("CLIENTS_DIR", f"{AGENT}/kirocrew-clients")):
        if re.findall(rf"^{key}=(.*)$", pins, re.MULTILINE) != [expected]:
            raise ValueError("guest bundle source roots differ from the fingerprint inventory")
    digest = hashlib.sha256(b"adp-dev-box-guest-source-v1\0")
    for name, (mode, content) in sorted(entries.items()):
        digest.update(name.encode() + b"\0" + mode.encode() + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def archived_fingerprint(root, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("guest source must be a full commit")
    archive = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", revision, "--", *INPUTS],
                             capture_output=True, check=False)
    if archive.returncode:
        raise ValueError("recorded guest source is unavailable in this checkout")
    entries = {}
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
        for member in source:
            if member.isdir():
                continue
            if not member.isfile() or member.name in entries:
                raise ValueError("guest source contains a link or duplicate file")
            entries[member.name] = ("100755" if member.mode & 0o111 else "100644", source.extractfile(member).read())
    return fingerprint(entries)


def directory_fingerprint(root):
    entries = {}
    for name in INPUTS:
        selected = root / name
        if not selected.exists() or selected.is_symlink():
            raise ValueError("guest build source is incomplete")
        for path in sorted(selected.rglob("*")) if selected.is_dir() else (selected,):
            if path.is_symlink():
                raise ValueError("guest source contains a link")
            if path.is_file():
                entries[path.relative_to(root).as_posix()] = (
                    "100755" if path.stat().st_mode & 0o111 else "100644", path.read_bytes())
    return fingerprint(entries)


def image_decision(image, *, root, source, account, environment, image_id, revision, image_source, profile):
    if not isinstance(image, dict) or (image.get("ImageId"), image.get("OwnerId"), image.get("State"), image.get("Public")) != (
            image_id, account, "available", False):
        raise ValueError("published AMI ownership or availability differs")
    if not re.fullmatch(r"[0-9a-f]{40}", image_source):
        raise ValueError("published AMI source pin is missing or invalid")
    raw_tags = image.get("Tags", [])
    tags = {item["Key"]: item["Value"] for item in raw_tags}
    expected = {"adp:component": "dev-box", "adp:environment": environment,
                "adp:image-builder": f"adp-{environment}-dev-box-image",
                "adp:image-revision": revision, "adp:source-revision": image_source}
    if len(tags) != len(raw_tags) or any(tags.get(key) != value for key, value in expected.items()):
        raise ValueError("published AMI ownership tags or release pins disagree")
    actual_profile = tags.get("adp:profile-revision", "")
    # Preserve the existing narrowly verified recovery for an old base build
    # whose DeleteParameter left a stale profile pin. Never accept a Crew tag.
    if not actual_profile and revision.startswith("base-") and "-crew-" not in revision:
        return "build"
    if not profile or actual_profile != profile or not revision.endswith("-crew-" + profile):
        raise ValueError("published AMI profile pin disagrees")
    current = archived_fingerprint(root, source)
    recorded = tags.get(TAG)
    if recorded is not None:
        if not isinstance(recorded, str) or not re.fullmatch(r"[0-9a-f]{64}", recorded):
            raise ValueError("published AMI guest fingerprint is invalid")
    else:
        try:
            recorded = archived_fingerprint(root, image_source)
        except ValueError:
            # Older images have only source provenance. A shallow checkout may
            # not have that commit; absence never proves content equality.
            return "build"
    return "reuse" if current == recorded else "build"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fingerprint", "decision"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source")
    for name in ("account", "environment", "region", "image-id", "image-revision", "image-source", "profile"):
        parser.add_argument("--" + name)
    args = parser.parse_args()
    try:
        if args.action == "fingerprint":
            print(archived_fingerprint(args.root, args.source) if args.source else directory_fingerprint(args.root))
        else:
            result = subprocess.run(["aws", "ec2", "describe-images", "--region", args.region,
                                     "--image-ids", args.image_id, "--output", "json"], capture_output=True, check=True)
            images = json.loads(result.stdout).get("Images", [])
            if len(images) != 1:
                raise ValueError("published AMI cannot be read uniquely")
            print(image_decision(images[0], root=args.root, source=args.source, account=args.account,
                                 environment=args.environment, image_id=args.image_id, revision=args.image_revision,
                                 image_source=args.image_source, profile=args.profile))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        parser.exit(1, f"Guest image source check refused: {exc if isinstance(exc, ValueError) else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
