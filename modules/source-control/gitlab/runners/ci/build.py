"""Build the static helper with a checksummed upstream Go toolchain."""

import hashlib
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import urllib.request

VERSION = "go1.27.4"
SHA256 = "7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840"


def build(output):
    with tempfile.TemporaryDirectory(prefix="adp-ci-build-") as directory:
        archive = Path(directory) / "go.tar.gz"
        with urllib.request.urlopen(f"https://go.dev/dl/{VERSION}.linux-amd64.tar.gz", timeout=60) as response, archive.open("wb") as target:
            while chunk := response.read(1024 * 1024):
                target.write(chunk)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
            raise ValueError("Go toolchain checksum mismatch")
        with tarfile.open(archive) as source:
            source.extractall(directory, filter="data")
        env = {**os.environ, "CGO_ENABLED": "0", "GOTOOLCHAIN": "local", "GOCACHE": directory + "/cache"}
        go = str(Path(directory) / "go/bin/go")
        subprocess.run([go, "test", "./..."], cwd=Path(__file__).parent, env=env, check=True)
        subprocess.run([go, "build", "-trimpath", "-ldflags=-s -w", "-o", output, "."], cwd=Path(__file__).parent, env=env, check=True)


if __name__ == "__main__":
    import sys

    build(str(Path(sys.argv[1]).resolve()))
