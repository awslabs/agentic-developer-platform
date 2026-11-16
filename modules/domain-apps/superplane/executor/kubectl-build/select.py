#!/usr/local/bin/python3 -I
"""Select only packaged, reviewed kubectl clients; never discover a live target."""

import json
import os
from pathlib import Path
import subprocess
import sys


CLIENT_ROOT = Path("/usr/local/libexec/superplane")
SERVER_CLIENTS = {
    "1.31": "1.31",
    "1.32": "1.31",
    "1.33": "1.34",
    "1.34": "1.34",
    "1.35": "1.34",
}
SELECTOR_FLAG = "--adp-server-version="


class SelectionRefused(ValueError):
    pass


def client_version_output(arguments):
    """Recognize a strictly local version read, including its output format."""
    if not arguments or arguments[0] != "version":
        return None
    client = False
    output = "text"
    index = 1
    while index < len(arguments):
        item = arguments[index]
        if item in {"--client", "--client=true"}:
            client = True
        elif item in {"-o", "--output"}:
            index += 1
            if index == len(arguments):
                return None
            output = arguments[index]
        elif item.startswith(("-o=", "--output=")):
            output = item.partition("=")[2]
        else:
            return None
        index += 1
    return output if client and output in {"text", "json", "yaml"} else None


def select(arguments):
    arguments = list(arguments)
    if arguments and arguments[0].startswith(SELECTOR_FLAG):
        version = arguments.pop(0)[len(SELECTOR_FLAG) :]
        if version not in SERVER_CLIENTS:
            raise SelectionRefused("server version has no reviewed kubectl client")
        if not arguments or any(arg.startswith(SELECTOR_FLAG) for arg in arguments):
            raise SelectionRefused("one server version and a command are required")
        return CLIENT_ROOT / ("kubectl-" + SERVER_CLIENTS[version]), arguments, False
    if any(arg.startswith(SELECTOR_FLAG) for arg in arguments):
        raise SelectionRefused("server version must precede the kubectl arguments")

    output = client_version_output(arguments)
    local = arguments[:]
    if local[:1] == ["--kubeconfig"] and len(local) >= 3:
        local = local[2:]
    elif local and local[0].startswith("--kubeconfig="):
        local = local[1:]
    # Offline config inspection must work before bootstrap can verify transport.
    # All network commands require the AWS-observed version from that bootstrap.
    if output is None and not (
        local[:1] == ["config"] or local[:1] == ["help"] or "--help" in local
    ):
        raise SelectionRefused("cluster commands require the verified server version")
    return CLIENT_ROOT / "kubectl-1.31", arguments, output == "json"


def main(arguments=None):
    try:
        binary, arguments, describe = select(
            sys.argv[1:] if arguments is None else arguments
        )
        if describe:
            result = subprocess.run(
                [str(binary), *arguments],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            payload = json.loads(result.stdout)
            if not isinstance(payload, dict):
                raise SelectionRefused("local client version is malformed")
            payload["adpClientSelector"] = {
                "version": 1,
                "supportedServerMinors": list(SERVER_CLIENTS),
            }
            print(json.dumps(payload))
            return 0
        os.execv(str(binary), [str(binary), *arguments])
    except (SelectionRefused, OSError, subprocess.SubprocessError, ValueError):
        print(
            "kubectl selection refused: a packaged client and verified supported server version are required",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
