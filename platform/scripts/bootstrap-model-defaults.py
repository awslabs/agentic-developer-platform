#!/usr/bin/env python3
"""Configure unset native Developer/Reviewer defaults during install or update.

Uses the active AWS profile and current target kubectl context. There is no
human login or probe scheduler dependency. Runtime readiness remains the
installer's next step; this command does not spend model tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from uuid import uuid4


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--expected-account", required=True)
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    p.add_argument(
        "--persona",
        default=os.environ.get("ADP_INSTALL_AGENT_PERSONA") or None,
        help="Configure only this persona; omitted initializes Developer and Reviewer",
    )
    p.add_argument(
        "--model",
        default=os.environ.get("ADP_INSTALL_AGENT_MODEL") or None,
        help="Override the selected persona's model, or Developer only when --persona is omitted",
    )
    p.add_argument("--namespace", default="adp-gateway")
    p.add_argument("--deploy", default="bedrockgateway")
    p.add_argument("--check", action="store_true")
    return p


def bootstrap(args):
    if not re.fullmatch(r"[0-9]{12}", args.expected_account):
        raise ValueError("invalid_expected_account")
    identity = subprocess.run(
        ["aws", "sts", "get-caller-identity", "--region", args.region, "--output", "json", "--no-cli-pager"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    caller = json.loads(identity.stdout)
    if caller.get("Account") != args.expected_account or not caller.get("Arn"):
        raise ValueError("installer_target_mismatch")
    base_command = [
        "kubectl",
        "exec",
        "-n",
        args.namespace,
        f"deploy/{args.deploy}",
        "--",
        "python",
        "-m",
        "src.admin.persona_models.bootstrap_defaults",
        "--expected-account",
        args.expected_account,
        "--region",
        args.region,
        "--installer-arn",
        caller["Arn"],
        "--operation-id",
        str(uuid4()),
    ]
    entries = []
    configured = True
    for persona in [args.persona] if args.persona else ["agent-codex-developer", "agent-codex-reviewer"]:
        command = base_command + ["--persona", persona]
        if args.model and (args.persona or persona == "agent-codex-developer"):
            command += ["--model", args.model]
        if args.check:
            command += ["--check"]
        response = subprocess.run(command, capture_output=True, text=True, timeout=120)
        try:
            result = json.loads(response.stdout)
        except ValueError:
            raise ValueError("gateway_bootstrap_response_unavailable") from None
        if not isinstance(result, dict) or type(result.get("configured")) is not bool:
            raise ValueError("gateway_bootstrap_response_invalid")
        entries.append(result)
        configured = configured and response.returncode == 0 and result["configured"]
    # Only this helper's structured result is emitted; kubectl diagnostics may
    # carry database connection details, so stderr is never copied to output.
    print(
        json.dumps({"status": "configured" if configured else "incomplete", "configured": configured, "runtime_verified": False, "entries": entries})
    )
    return 0 if configured else 1


def main():
    try:
        return bootstrap(parser().parse_args())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        reason = (
            str(exc) if type(exc) is ValueError and str(exc).startswith(("installer_", "invalid_", "gateway_")) else "bootstrap_dependency_failed"
        )
        print(json.dumps({"status": "incomplete", "configured": False, "reason": reason}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
