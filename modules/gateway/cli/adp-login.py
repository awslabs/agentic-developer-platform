#!/usr/bin/env python3
"""Explicit native password sign-in for ordinary ADP users and administrators."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adp_common as common


def parser():
    class LoginParser(common.Parser):
        def error(self, message):
            raise common.CliError("Unsupported sign-in options. Use the prompt or protected JSON input for credentials.", "usage_error", 1)
    root = LoginParser(prog="adp login --method password")
    root.add_argument("--gateway-url", required=True)
    credentials = root.add_mutually_exclusive_group()
    credentials.add_argument("--credentials-file", help="Private 0600 JSON credentials")
    credentials.add_argument("--credentials-stdin", action="store_true", help="Read credentials as JSON from standard input")
    root.add_argument("--json", action="store_true")
    return root


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    try:
        args = parser().parse_args(argv)
        client = common.Api(gateway=args.gateway_url)
        auth = common.load_provider("adp-admin.py")
        if auth is None:
            raise common.CliError("Sign-in helper is missing. Run adp update.", "provider_unavailable", 4)
        return common.emit(auth.login(args, client, administrator=False), as_json)
    except (common.CliError, OSError, ValueError, KeyError, TypeError) as error:
        return common.report_error(error, "login", as_json)
    except (KeyboardInterrupt, EOFError):
        return common.report_error(common.CliError("Sign-in interrupted.", "interrupted", 130), "login", as_json)


if __name__ == "__main__":
    sys.exit(main())
