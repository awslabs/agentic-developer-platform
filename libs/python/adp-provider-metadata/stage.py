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
    # A checkout link must refer to this exact canonical package. An extracted
    # source tree may already contain real copies, but divergent copies refuse.
    if target.is_symlink():
        if target.resolve() != SOURCE:
            raise ValueError("provider metadata link differs from canonical source")
        target.unlink()
    elif target.exists():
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


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
