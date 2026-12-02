#!/usr/bin/env python3
"""Write the original issue's short-lived namespace credential without printing it."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import time
import uuid


def export(api, workspace, path):
    workspace = str(uuid.UUID(workspace))
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("Use an absolute private output path")
    # Export reads the controller's existing token; it does not issue one or
    # submit capacity. Rotation can briefly publish a replacement before its
    # verification/active receipt and the API volume have caught up.
    deadline = time.monotonic() + 60
    waiting = False
    while True:
        try:
            result = api.request(
                "POST",
                "/superplane/v1/workspaces/" + workspace + "/kubeconfig",
                {"product_run_id": api.run_id},
                timeout=min(15, max(0.1, deadline - time.monotonic())),
            )
            break
        except Exception as error:
            # IssueRunApi preserves these structured CliError fields. Never
            # retry authorization failures, unknown POST outcomes or other 503s.
            remaining = deadline - time.monotonic()
            if (
                getattr(error, "status_code", None) != 503
                or getattr(error, "code", None) != "namespace_credential_unavailable"
                or remaining <= 0
            ):
                raise
            if not waiting:
                print(
                    "Namespace credential is rotating; waiting for its current projection.",
                    file=sys.stderr,
                )
                waiting = True
            time.sleep(min(2, remaining))
            if time.monotonic() >= deadline:
                raise
    result = result.get("detail", result)
    value = result["kubeconfig"]
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2**20
        or datetime.fromisoformat(result["expires_at"]) <= datetime.now(timezone.utc)
    ):
        raise ValueError("Current namespace credential unavailable")
    # Never overwrite a file or follow a symlink. Refresh uses a fresh private
    # filename, then the caller switches KUBECONFIG and removes the expired file.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"path": str(path), "expires_at": result["expires_at"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--output-file", required=True)
    args = parser.parse_args()
    executable = shutil.which("adp")
    if not executable:
        raise ValueError("Installed ADP issue transport unavailable")
    sys.path.insert(0, str(Path(executable).resolve().parent))
    import adp_common

    transport = adp_common.load_provider("adp-superplane.py").IssueRunApi()
    print(json.dumps(export(transport, args.workspace, args.output_file)))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(
            "Namespace credential export refused; no human or AWS fallback.",
            file=sys.stderr,
        )
        raise SystemExit(1)
