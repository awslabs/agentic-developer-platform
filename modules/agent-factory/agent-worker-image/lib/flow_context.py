"""Read current Product facts using this hosted AI-DLC run's identity."""

import argparse
import json
import sys

from lib.mediated_github import MediatedError, _request

PATH = "/internal/v1/agent/self/flow-authoring-context"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product")
    parser.add_argument("--project")
    args = parser.parse_args(argv)
    if bool(args.product) != bool(args.project):
        parser.error("select both --product and --project from the returned choices")
    selection = {"product_id": args.product, "project_id": args.project} if args.product else {}
    try:
        result = _request(selection, path=PATH, max_response_bytes=512 * 1024)
        if result.get("schema_version") != 1 or not isinstance(result.get("repository_context"), dict):
            raise MediatedError("invalid authoring context response")
        print(json.dumps(result, indent=2))
        return 0
    except MediatedError as exc:
        print(f"Product context unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
