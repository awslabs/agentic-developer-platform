"""Prepare verified public check-image inputs; never publish or invoke AWS."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
from urllib.request import urlopen


def prepare(source, output):
    bundle_path = source / "bundle.json"
    bundle = json.loads(bundle_path.read_text())
    policy = json.loads((source / "check-policy.json").read_text())
    if policy != {
        "bundle_sha256": sha256(bundle_path.read_bytes()).hexdigest(),
        "lock_sha256": sha256(
            (source / "wheelhouse-lock.json").read_bytes()
        ).hexdigest(),
        "oracle_version": bundle["oracle_version"],
        "commands": [bundle["command"]],
    }:
        raise ValueError("Check policy differs from the pinned product bundle")
    for name, expected in bundle["image_files"].items():
        if (
            Path(name).name != name
            or sha256((source / name).read_bytes()).hexdigest() != expected
        ):
            raise ValueError("Check-image recipe bytes differ from the bundle: " + name)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    wheelhouse = output / "wheelhouse"
    wheelhouse.mkdir(exist_ok=True)
    lock = json.loads((source / "wheelhouse-lock.json").read_text())
    names = {wheel["filename"] for wheel in lock["wheels"]}
    if any(path.name not in names for path in wheelhouse.iterdir()):
        raise ValueError("The build wheelhouse contains unselected files")
    for wheel in lock["wheels"]:
        name, url = wheel["filename"], wheel["url"]
        if Path(name).name != name or not url.startswith(
            "https://files.pythonhosted.org/"
        ):
            raise ValueError("Wheel must use its selected public PyPI file")
        path = wheelhouse / name
        if path.exists():
            data = path.read_bytes()
        else:
            with urlopen(url, timeout=60) as response:
                data = response.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024 or sha256(data).hexdigest() != wheel["sha256"]:
            raise ValueError(
                "Downloaded wheel differs from its selected digest: " + name
            )
        if not path.exists():
            path.write_bytes(data)
            path.chmod(0o644)
    for name in (*bundle["image_files"], "bundle.json", "check-policy.json"):
        shutil.copyfile(source / name, output / name)
        (output / name).chmod(0o644)
    return {
        "result": "prepared",
        "wheels": len(names),
        "bundle_sha256": policy["bundle_sha256"],
        "lock_sha256": policy["lock_sha256"],
        "directory": str(output),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    arguments = parser.parse_args()
    print(
        json.dumps(
            prepare(Path(__file__).resolve().parent, arguments.directory.resolve()),
            indent=2,
        )
    )
