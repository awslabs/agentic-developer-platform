#!/usr/bin/env python3
"""CLI entrypoint for the software development evaluation harness (#9710).

Example (against integration-test, with the token files used exactly as
modules/smart-gateway/endpoint/scripts/live_verify.py uses them -- 0600,
never printed, never committed):

    python3 run.py --gateway-url https://gateway.example.com/api \\
        --admin-token-file /private/admin-token --test-token-file /private/test-token \\
        --tasks 15 --output /tmp/eval-harness-report.json
"""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from arms.smart_endpoint import GatewaySession, build_arms  # noqa: E402
from cost import read_usage_cost, resolve_identity  # noqa: E402
from eval_datasets import exercism_python  # noqa: E402
from harness import Report, run_arm  # noqa: E402
from scorer import PytestScorer  # noqa: E402


def _read_token(path: str) -> str:
    return Path(path).read_text().strip()


def build_parser() -> argparse.ArgumentParser:
    """Separated from main() so a CLI-level test can parse the documented
    --sandbox-command example and inspect the exact argv without making any
    network call."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--gateway-url", required=True, help="Gateway base URL ending in /api"
    )
    parser.add_argument(
        "--admin-token-file",
        required=True,
        help="Path to a platform-admin bearer token (0600)",
    )
    parser.add_argument(
        "--test-token-file",
        required=True,
        help="Path to the dedicated test principal's bearer token (0600)",
    )
    parser.add_argument(
        "--tasks",
        type=int,
        default=None,
        help="Bound the dataset to the first N tasks (after any --difficulty filter)",
    )
    parser.add_argument(
        "--difficulty", choices=exercism_python.DIFFICULTIES, default=None
    )
    parser.add_argument(
        "--task-ids",
        nargs="+",
        default=None,
        help="Exact task ids to run, in this order; overrides --difficulty and --tasks",
    )
    parser.add_argument(
        "--arms",
        nargs="+",
        default=None,
        help="Subset of arm names to run (default: all four)",
    )
    parser.add_argument(
        "--sandbox-command",
        default=None,
        help=(
            "ONE shell-quoted string: the prefix argv that execs the trailing pytest "
            "command inside a real sandbox (e.g. bubblewrap/firejail denying network, "
            "ending in the separator that tool needs). Quoted as a single argument so "
            "argparse never mistakes the sandbox tool's own flags (e.g. --ro-bind) for "
            "harness options; it is split with shlex before use. '{workdir}' is replaced "
            "with the scoring directory for that call. Example: --sandbox-command "
            '"bwrap --ro-bind /usr /usr --bind {workdir} {workdir} --unshare-net --"'
        ),
    )
    parser.add_argument(
        "--allow-unsandboxed-candidates",
        action="store_true",
        help=(
            "Explicitly accept running model-generated code directly on this host with no "
            "per-candidate sandbox. Only pass this when isolation is handled at a different "
            "layer (the whole harness already runs in a disposable container or VM)."
        ),
    )
    parser.add_argument("--output", type=Path, default=Path("eval-harness-report.json"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    tasks = exercism_python.load_tasks(
        difficulty=args.difficulty, limit=args.tasks, task_ids=args.task_ids
    )
    if not tasks:
        parser.error("no tasks selected")

    session = GatewaySession(
        gateway_url=args.gateway_url,
        admin_token=_read_token(args.admin_token_file),
        test_token=_read_token(args.test_token_file),
    )
    available_arms = build_arms(session)
    selected = args.arms or list(available_arms)
    unknown = [name for name in selected if name not in available_arms]
    if unknown:
        parser.error(f"unknown arm(s) {unknown}; choose from {sorted(available_arms)}")

    # Resolved once, from the token itself -- never guessed or hardcoded -- and
    # reused for every arm's cost window.
    org_id, user_id = resolve_identity(session.gateway_url, session.test_token)

    scorer = PytestScorer(
        sandbox_command=shlex.split(args.sandbox_command)
        if args.sandbox_command
        else None,
        allow_unsandboxed=args.allow_unsandboxed_candidates,
    )
    arm_reports = []
    for name in selected:
        arm = available_arms[name]
        prepare = getattr(arm, "prepare", None)
        cleanup = getattr(arm, "cleanup", None)
        print(f"=== {name} ({len(tasks)} tasks) ===", flush=True)
        try:
            if prepare:
                prepare()
            arm_reports.append(
                run_arm(
                    tasks,
                    arm,
                    scorer,
                    read_cost=lambda start, end: read_usage_cost(
                        session.gateway_url,
                        session.admin_token,
                        org_id=org_id,
                        user_id=user_id,
                        start=start,
                        end=end,
                    ),
                )
            )
        finally:
            # A failed prepare() still left state on the gateway (e.g. an
            # admitted enable operation); cleanup must still run, and its own
            # failure must never mask the real error above or stop later arms.
            if cleanup:
                try:
                    cleanup()
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort, logged, never swallowed
                    print(
                        f"warning: cleanup for arm {name!r} failed: {cleanup_error}",
                        file=sys.stderr,
                    )

    report = Report(arms=tuple(arm_reports))
    report.write(args.output)
    print()
    print(report.summary_text())
    print(f"\nFull report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
