#!/usr/bin/env python3
"""Manage your own Smart Endpoint preference for Claude Code."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adp_common as common  # noqa: E402

COMMAND = "smart-endpoint"
PATH = "/me/smart-endpoint"


def parser():
    root = common.Parser(prog="adp smart-endpoint", description=__doc__)
    areas = root.add_subparsers(dest="action", required=True)
    for action in ("enable", "disable", "status"):
        area = areas.add_parser(action)
        area.add_argument("--json", action="store_true")
    return root


def run(args, api):
    if args.action == "status":
        result = api.request("GET", PATH)
    else:
        common.ensure_can_mutate("smart_endpoint.self.write")
        result = api.request("PUT", PATH, {"persona_key": "claude-code", "enabled": args.action == "enable"})
    if (
        not isinstance(result, dict)
        or result.get("persona_key") != "claude-code"
        or type(result.get("enabled")) is not bool
        or result.get("source") not in {"preference", "platform_observed"}
    ):
        raise common.CliError("Smart Endpoint returned an invalid preference. Check its status before retrying.", "invalid_response", 5)
    return common.envelope("ok", f"smart-endpoint {args.action}", result)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    try:
        args = parser().parse_args(argv)
        return common.emit(run(args, common.Api()), args.json)
    except (common.CliError, OSError, ValueError, TypeError) as exc:
        return common.report_error(exc, COMMAND, as_json)
    except KeyboardInterrupt:
        return common.report_error(
            common.CliError("Interrupted. Check `adp smart-endpoint status` before retrying a change.", "interrupted", 130),
            COMMAND,
            as_json,
        )


if __name__ == "__main__":
    sys.exit(main())
