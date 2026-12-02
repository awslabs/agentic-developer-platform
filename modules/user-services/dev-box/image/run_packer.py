#!/usr/bin/env python3
"""Run one Packer build, reporting bounded error categories without debug secrets."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile


def failure_categories(path):
    # Debug output can contain credentials, environment and key material. Only
    # fixed labels derived from SSH failure lines may leave the private log.
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 1024 * 1024))
        tail = stream.read().decode("utf-8", errors="replace").lower()
    patterns = {
        "ssh_authentication_failed": ("unable to authenticate", "no supported methods remain"),
        "ssh_algorithm_mismatch": ("no common algorithm", "no common host key algorithm"),
        "ssh_connection_refused": ("connection refused",),
        "ssh_connection_reset": ("connection reset by peer",),
        "ssh_connection_timeout": ("i/o timeout", "connection timed out", "timeout during ssh handshake"),
        "ssh_connection_closed": ("eof", "closed network connection"),
    }
    lines = [line for line in tail.splitlines() if any(marker in line for marker in
             ("ssh handshake err:", "reconnection error:", "error uploading script:"))]
    return sorted({label for label, terms in patterns.items()
                   if any(term in line for line in lines for term in terms)}) or ["unclassified"]


def main(args):
    with tempfile.TemporaryDirectory(prefix="adp-packer-") as directory:
        log = Path(directory) / "debug.log"
        log.touch(mode=0o600)
        result = subprocess.run(
            ["packer", "build", "-color=false", *args],
            env={**os.environ, "PACKER_LOG": "1", "PACKER_LOG_PATH": str(log)},
            check=False,
        )
        if result.returncode:
            try:
                categories = failure_categories(log)
            except OSError:
                categories = ["diagnostics_unavailable"]
            print("Packer failure categories: " + ", ".join(categories), file=sys.stderr)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
