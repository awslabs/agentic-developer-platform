"""Execute a pinned controlled scenario without promoting offline tests to live proof."""

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import verify_campaign

REPOSITORY = Path(__file__).resolve().parents[4]
OFFLINE_STORIES = frozenset(("S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S13"))
RUNNER = """import runpy, sys, unittest
try:
    runpy.run_path(sys.argv[1], run_name='__scenario__')[sys.argv[2]]()
except unittest.SkipTest:
    sys.exit(2)
except Exception:
    sys.exit(1)
"""


def execute(manifest, plan, criterion_id, *, repository=REPOSITORY, run=subprocess.run):
    """Return a source receipt for a pinned Insights selector, never live acceptance."""
    pins = verify_campaign._pilot_pins(manifest)
    required = (verify_campaign.required_closure_criteria(plan) if isinstance(criterion_id, str) and criterion_id.startswith("S08-")
                else verify_campaign.required_pilot_criteria(plan))
    if not isinstance(criterion_id, str) or criterion_id not in required:
        raise ValueError("required scenario is absent from the frozen inventory")
    row = required[criterion_id]
    reference = row.get("scenario_reference")
    story = row.get("story")
    if (story not in OFFLINE_STORIES or
            row.get("scenario_kind") not in ("automatic-e2e", "automatic-integration") or
            not isinstance(reference, str) or reference.count("::") != 1):
        raise ValueError("controlled scenario has no executable producer")
    scenario, selector = reference.split("::")
    if (scenario != f"modules/insights/tests/devlake_poc/test_{story.lower()}.py" or
            not re.fullmatch(r"test_[a-z0-9_]+", selector)):
        raise ValueError("controlled scenario has no executable producer")
    repository = Path(repository).resolve()
    revision = run(["git", "rev-parse", "HEAD"], cwd=repository, capture_output=True, timeout=15, check=False)
    if revision.returncode or revision.stdout.decode().strip() != pins["source_revision"]:
        raise ValueError("scenario checkout differs from pinned source revision")
    path = repository / scenario
    content = path.read_bytes()
    if not content or len(content) > 1024 * 1024:
        raise ValueError("scenario source is unavailable or unbounded")
    pinned = run(["git", "show", f"HEAD:{scenario}"], cwd=repository, capture_output=True,
                 timeout=15, check=False)
    if pinned.returncode or pinned.stdout != content:
        raise ValueError("scenario source differs from pinned checkout")
    tree = ast.parse(content)
    if not any(isinstance(node, ast.FunctionDef) and node.name == selector for node in tree.body):
        raise ValueError("controlled scenario selector is absent from pinned source")
    result = run([sys.executable, "-c", RUNNER, str(path), selector], cwd=repository,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300, check=False)
    measured = {0: "pass", 1: "fail", 2: "skipped"}.get(result.returncode, "not-run")
    return {**pins, "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
            "observer": "controlled-scenario-runner", "evidence_ref": reference,
            "outcome": "not-run" if measured == "pass" else measured, "observations": {"scenario_execution": {
                "scope": "offline-contract", "selector": reference,
                "source_sha256": hashlib.sha256(content).hexdigest(), "status": measured}}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Emit one pinned offline scenario observation")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--criterion-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise ValueError("protected source workflow context is required")
    if (args.manifest.is_symlink() or not args.manifest.is_file() or
            args.manifest.stat().st_uid != os.getuid() or
            stat.S_IMODE(args.manifest.stat().st_mode) & 0o077):
        raise ValueError("private campaign manifest is required")
    if args.output.is_symlink() or not args.output.parent.is_dir():
        raise ValueError("private observation destination is required")
    manifest = verify_campaign._load_document(args.manifest, "manifest")
    mapping = args.plan.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping).hexdigest():
        raise ValueError("accepted inventory differs from pinned source")
    plan = verify_campaign._load_document(args.plan, "acceptance plan")
    document = execute(manifest, plan, args.criterion_id)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(document, output, sort_keys=True)


if __name__ == "__main__":
    main()
