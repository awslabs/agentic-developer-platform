"""Stage the canonical rules as real, digest-verified private package files."""

import hashlib
import json
from pathlib import Path
import shutil
import sys

SOURCE = Path(__file__).resolve().parent / "adp_provider_metadata"


def sources():
    files = sorted(SOURCE.glob("*.py"))
    if not files or any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError("provider metadata source must contain reviewed regular files")
    return {path.name: path.read_bytes() for path in files}


def stage(target):
    payloads = sources()
    # Never follow source or target links during the build.
    if target.is_symlink():
        raise ValueError("provider metadata link differs from canonical source")
    elif target.exists():
        if any(path.is_symlink() for path in target.glob("*.py")):
            raise ValueError("provider metadata copy differs from canonical source")
        actual = {path.name: path.read_bytes() for path in target.glob("*.py")}
        if actual != payloads:
            raise ValueError("provider metadata copy differs from canonical source")
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for name, payload in payloads.items():
        (target / name).write_bytes(payload)
    digests = {
        name: hashlib.sha256(payload).hexdigest() for name, payload in payloads.items()
    }
    if {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in target.glob("*.py")
    } != digests:
        raise ValueError("staged provider metadata failed digest verification")
    (target / "_source.json").write_text(json.dumps(digests, sort_keys=True) + "\n")


def stage_sdist(make_tree, base_dir, files, *, root, package_path):
    """Keep mapped external files from escaping setuptools' release directory."""
    local = []
    for name in files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            source = (root / path).resolve()
            if source.parent != SOURCE or source.name not in sources():
                raise ValueError("unexpected external source-distribution input")
        else:
            local.append(name)
    make_tree(base_dir, local)
    stage(Path(base_dir) / package_path)
    # The generated source manifest must describe this self-contained archive.
    payloads = [str(package_path / name) for name in [*sources(), "_source.json"]]
    for manifest in Path(base_dir).rglob("*.egg-info/SOURCES.txt"):
        manifest.write_text("\n".join(sorted(set(local + payloads))) + "\n")


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
