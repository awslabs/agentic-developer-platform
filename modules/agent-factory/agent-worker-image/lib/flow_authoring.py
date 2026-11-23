"""Hosted flow validation, using bundled authoring checks and the live schema preview.

No gateway source checkout is needed. Preview is read-only; this module cannot
register, accept or dispatch a flow. Finalization never rewrites committed plans.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import runpy
import sys


def shared_helpers() -> Path:
    image = Path(__file__).resolve().parents[1] / "skills" / "_shared"
    if image.is_dir():
        return image
    # Source checkout, for development/tests. Never load helpers from the target repo.
    source = Path(__file__).resolve().parents[2] / "skills" / "_shared"
    if source.is_dir():
        return source
    raise ValueError("Worker image is missing the shared flow authoring helpers")


def check(document: dict, preview: dict | None = None) -> None:
    runpy.run_path(str(shared_helpers() / "check_proposal.py"))["check"](document, preview)


def prepare_document(document: dict, artifact: Path, *, write_defaults: bool = False) -> dict:
    facts_path = artifact.with_name("authoring-facts.json")
    facts = json.loads(facts_path.read_text()) if facts_path.exists() else {}
    resolve = runpy.run_path(str(shared_helpers() / "prerequisite_defaults.py"))["resolve_defaults"]
    prepared, report = resolve(document, facts)
    report_path = artifact.with_name("prerequisite-defaults.json")
    if write_defaults and (any(report.values()) or not report_path.exists()):
        report_path.write_text(json.dumps(report, indent=2) + "\n")
    if report["unresolved"] or report["policy_suggestions"]:
        raise ValueError(
            "Resolve Product prerequisite choices before submission: " + json.dumps(report)
        )
    check(prepared)
    if prepared != document:
        if not write_defaults:
            raise ValueError(
                "Product defaults have not been saved in the reviewed proposal. Run "
                "adp-flow-validate --write-defaults <proposal.json>, review and commit the result, then retry."
            )
        artifact.write_text(json.dumps(prepared, indent=2) + "\n")
    return prepared


def preview_document(document: dict, *, timeout: int = 30, amendment: bool = False) -> dict:
    from lib.engine_registration import _post_document, _run_context

    endpoint, tenant, run_id = _run_context()
    if not amendment and (document.get("proposed_execution_policy") or {}).get("org_id") != tenant:
        raise ValueError("proposed_execution_policy.org_id must match the resolved run tenant")
    preview = _post_document(
        endpoint + "/agent/orchestration/flows/drafts/preview",
        {**document, "org_id": tenant},
        run_id=run_id,
        endpoint_base=endpoint,
        timeout=timeout,
        retry=True,
    )
    try:
        if amendment:
            # Legacy replacement plans may retain an accepted policy and need
            # not adopt new-flow authoring defaults. Commissioning, gate changes
            # and base-version checks remain the amendment endpoint's job.
            if preview.get("would_register") is not True:
                raise ValueError("amendment schema preview refused")
        else:
            check(document, preview)
    except ValueError as exc:
        raise ValueError(
            f"{exc}; gateway violations: {json.dumps(preview.get('violations', []))}"
        ) from exc
    if (
        not isinstance(preview.get("plan_hash"), str)
        or not preview["plan_hash"]
        or preview.get("plan_hash_is_bindable") is not True
    ):
        raise ValueError("Gateway preview did not return a bindable plan hash")
    return preview


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proposal", type=Path)
    parser.add_argument(
        "--authored",
        action="store_true",
        help="accept an unresolved top-level tenant (stamped only in preview)",
    )
    parser.add_argument(
        "--write-defaults",
        action="store_true",
        help="save resolved defaults for review before committing",
    )
    parser.add_argument(
        "--amendment",
        action="store_true",
        help="preview replacement-plan schema without rewriting legacy policy or defaults",
    )
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.proposal.read_text())
        if not isinstance(document, dict):
            raise ValueError("proposal must be a JSON object")
        if args.amendment and args.write_defaults:
            raise ValueError("--write-defaults cannot rewrite an amendment")
        if not args.amendment:
            document = prepare_document(document, args.proposal, write_defaults=args.write_defaults)
        preview = preview_document(document, amendment=args.amendment)
        kind = "replacement-plan schema" if args.amendment else "bounded flow draft"
        print(
            f"Validated {kind}; preview plan hash: {preview['plan_hash']}. Nothing registered or dispatched."
        )
        return 0
    except Exception as exc:
        print(f"Flow validation incomplete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
