"""Verify the explicit Superplane package inside a network-isolated worker image."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess


PACKAGE = "modules/domain-apps/superplane/agent/"
INSPECT = r"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

expected = json.loads(sys.argv[1])
root = Path("/app")
observed = {}
for relative, checksum in expected["assets"].items():
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise ValueError("Required installed Superplane asset missing")
    observed[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
if observed != expected["assets"]:
    raise ValueError("Installed Superplane package differs from source")
result = subprocess.run(
    [sys.executable, "-I", str(root / "skills/skypilot/scripts/capacity_task.py"),
     "--name", "release-check", "--gpu", "H100:1", "--nodes", "1",
     "--disk-gb", "100", "--hold-seconds", "600", "--cloud", "aws", "--spot"],
    check=True, capture_output=True, text=True, timeout=20,
)
task = json.loads(result.stdout)
if task["resources"]["cloud"] != "aws" or task["resources"]["use_spot"] is not True:
    raise ValueError("Installed planning helper returned an incompatible task")
print(json.dumps({**expected, "helper_verified": True}, sort_keys=True))
"""


def expected_package(read):
    raw = read(PACKAGE + "package-manifest.json")
    manifest = json.loads(raw)
    assets = manifest.get("assets")
    if (
        manifest.get("python_dependencies") != []
        or not isinstance(assets, list)
        or not assets
        or any(
            not isinstance(asset, str)
            or PurePosixPath(asset).is_absolute()
            or ".." in PurePosixPath(asset).parts
            or not asset.startswith(("personas/", "skills/"))
            for asset in assets
        )
    ):
        raise ValueError("Invalid Superplane package manifest")
    return {
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "assets": {
            asset: hashlib.sha256(read(PACKAGE + asset)).hexdigest() for asset in assets
        },
    }


def verify_image(image, expected, run=subprocess.run):
    result = run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=256m",
            "--user=65534:65534",
            "--entrypoint=python3",
            image,
            "-I",
            "-c",
            INSPECT,
            json.dumps(expected),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    observed = json.loads(result.stdout)
    if observed != {**expected, "helper_verified": True}:
        raise ValueError("Installed Superplane package verification differs")
    return {"image": image, **observed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source-root", required=True, type=Path)
    args = parser.parse_args()
    expected = expected_package(lambda path: (args.source_root / path).read_bytes())
    print(json.dumps(verify_image(args.image, expected), sort_keys=True))


if __name__ == "__main__":
    main()
