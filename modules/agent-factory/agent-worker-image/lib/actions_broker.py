"""Bounded worker-side bridge to the gateway's typed Actions endpoints."""

import json
import sys

from .mediated_github import _request

PATHS = {
    "actions_dispatch": "/internal/v1/agent/actions/dispatch",
    "actions_rerun": "/internal/v1/agent/actions/rerun",
    "actions_runs": "/internal/v1/agent/actions/runs",
    "actions_run": "/internal/v1/agent/actions/run",
    "actions_logs": "/internal/v1/agent/actions/logs",
}


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in PATHS:
        raise SystemExit("unsupported Actions operation")
    body = sys.stdin.read(8193)
    if len(body) > 8192:
        raise SystemExit("Actions request exceeds limit")
    result = _request(json.loads(body), path=PATHS[sys.argv[1]])
    print(json.dumps(result))


if __name__ == "__main__":
    main()
