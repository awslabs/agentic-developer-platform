"""Reproduce the Forge CLI archive with its version changed and embedded shrinkwrap removed.

The official archive embeds a shrinkwrap that npm installs even when the root
lockfile and overrides select patched versions. Preserve all application and
license files and let the project lockfile control the complete dependency resolution.
"""

import argparse
import base64
import copy
import gzip
import hashlib
import io
import json
import tarfile
import urllib.request
from pathlib import Path


def build(root):
    lock = json.loads((root / "cli-maintenance.json").read_text())
    upstream = lock["upstream"]
    with urllib.request.urlopen(upstream["url"], timeout=60) as response:
        original = response.read()
    digest = base64.b64encode(hashlib.sha512(original).digest()).decode()
    assert upstream["integrity"] == "sha512-" + digest, "Upstream archive changed"
    files = {}
    with tarfile.open(fileobj=io.BytesIO(original), mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            assert member.isfile() and member.name.startswith("package/")
            files[member.name] = archive.extractfile(member).read()
    package = json.loads(files["package/package.json"])
    shrinkwrap = json.loads(files["package/npm-shrinkwrap.json"])
    assert package["version"] == shrinkwrap["version"] == upstream["version"]
    package["version"] = lock["version"]
    files["package/package.json"] = (json.dumps(package, indent=2) + "\n").encode()
    members = [m for m in members if m.name != "package/npm-shrinkwrap.json"]
    result = io.BytesIO()
    with gzip.GzipFile(fileobj=result, mode="wb", filename="", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.GNU_FORMAT) as output:
            for member in sorted(members, key=lambda m: m.name):
                member = copy.copy(member)
                member.mtime = member.uid = member.gid = 0
                member.uname = member.gname = ""
                member.pax_headers = {}
                member.size = len(files[member.name])
                output.addfile(member, io.BytesIO(files[member.name]))
    return root / f"forge-cli-{lock['version']}.tgz", result.getvalue()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    path, payload = build(Path(__file__).resolve().parent)
    if args.check:
        assert path.read_bytes() == payload, "Maintained archive is not reproducible"
    else:
        path.write_bytes(payload)
    print(hashlib.sha256(payload).hexdigest(), path.name)
