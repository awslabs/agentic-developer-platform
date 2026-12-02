"""Dispatch one deployment live suite; only private journals contain identities."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys

from .common import Context, Refused, SUITES, require, save


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, required=True)
    parser.add_argument("--mode", choices=("preflight", "run", "observe", "continue", "cleanup"), default="preflight")
    parser.add_argument("--qualification", required=True)
    parser.add_argument("--release-sha", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    result = {"suite": args.suite, "mode": args.mode, "status": "failed", "cleanup": "not_started"}
    context = scenario = None
    cleanup_failure = None
    preserve_private_credentials = False
    try:
        target = json.loads(os.environ.pop("ADP_LIVE_TARGET_JSON"))
        context = Context(target, args.directory, args.qualification, args.release_sha, mode=args.mode, suite=args.suite)
        if args.suite == "tools":
            from .tools import Tools
            scenario = Tools(context)
            scenario.__enter__()
        elif args.suite == "devbox":
            from .devbox import Devbox
            scenario = Devbox(context)
        else:
            from .gitlab import Gitlab
            scenario = Gitlab(context)
        context.provenance()
        context.retained_health()
        scenario.preflight()
        if args.mode == "preflight":
            result["status"] = "ready_live_tests_not_run"
        elif args.mode == "run":
            scenario.run()
            result["status"] = "passed"
        elif args.mode == "continue":
            # GitLab continues unattempted gates only. Other suites have no paid
            # continuation path; their original operations can only be observed.
            if args.suite == "gitlab":
                scenario.advance()
            else:
                scenario.observe()
            result["status"] = "passed"
        elif args.mode == "observe":
            scenario.observe()
            require(context.journal.value.get(args.suite + ".cleanup") in {
                "confirmed", "stopped_workspace_retained", "issue_closed_flow_archived_delivery_and_planner_evidence_retained"
            }, "original_acceptance_cleanup_pending")
            result["cleanup"] = "confirmed"
            result["status"] = "passed"
        else:
            scenario.cleanup()
            result["status"], result["cleanup"] = "cleanup_only_not_acceptance", "confirmed"
    except Exception as error:
        result["failure"] = str(error) if isinstance(error, Refused) else type(error).__name__
    finally:
        if scenario and args.mode in {"run", "continue"}:
            try:
                scenario.cleanup()
                result["cleanup"] = "confirmed"
            except Exception as error:
                cleanup_failure = str(error) if isinstance(error, Refused) else type(error).__name__
                result["cleanup"], result["cleanup_failure"] = "pending", cleanup_failure
                result["status"] = "failed"
        if context:
            try:
                context.retained_health()
            except Exception as error:
                result["status"] = "failed"
                result["retained_health_failure"] = str(error) if isinstance(error, Refused) else type(error).__name__
        if scenario and args.suite == "tools" and scenario.client:
            scenario.__exit__(None, None, None)
        if scenario and args.suite == "gitlab":
            try:
                scenario.logout()
            except Exception:
                preserve_private_credentials = True
                result["credential_cleanup"] = "pending_private_runner_container_retained"
                result["status"] = "failed"
        if context:
            try:
                context.journal.record("result", result)
            except Exception:
                result["status"], result["journal_failure"] = "failed", "final_journal_write_failed"
        # Also remove an isolated login created by a partially failed Context.
        # Credentials, SSH keys and grant URLs never enter the evidence directory.
        if not preserve_private_credentials:
            shutil.rmtree(args.directory.parent / (args.suite + "-auth"), ignore_errors=True)
        save(args.directory / "summary.json", result)
        print(json.dumps(result, sort_keys=True))
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
                summary.write(f"{args.suite}: **{result['status']}**; cleanup: {result['cleanup']}.\n\n")
                if result.get("failure"):
                    summary.write("Check: `" + result["failure"] + "`. Inspect the private journal before continuing.\n\n")
    return 0 if result["status"] in {"passed", "ready_live_tests_not_run", "cleanup_only_not_acceptance"} else 1


if __name__ == "__main__":
    sys.exit(main())
