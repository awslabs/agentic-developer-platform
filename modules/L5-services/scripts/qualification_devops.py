#!/usr/bin/env python3
"""Roll DA19 private selector readbacks into one public delivery-evidence/v2 record.

The rollup publishes no private evidence and no target identities. It keeps only
what an independent verifier holding the private evidence can re-derive: the
reviewed source/definition/runtime revisions, the run identity, the exact
accepted EC and AC/SCN sets, the two R3 live checks, salt-free SHA-256
references for every private identity and readback, and the selected
two-project scope expressed as digests, counts and distinctness.

Success booleans alone never qualify. Every selector summary must carry a
run-bound private evidence digest, artifact digests equal to the published
release, independent readback references and a current observation time; a
missing, stale or self-referential summary becomes a blocker, and blockers fail
the job unless --report-only is requested.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLAN = ROOT / "docs/l5-services/devopsagnent/delivery-plan.json"
SCHEMA = "delivery-evidence/v2"
EVIDENCE_NAME = "l5-devops-qualification"
REQUIRED_JOB = "L5 release and live qualification"
REVISION = "R3-secure-native-ui-ingress"
ARTIFACTS = ("api", "ui", "cli", "mcp", "worker")
SELECTORS = ("journeys", "recovery", "context", "portability", "acceptance")
LIVE_CHECKS = ("sso-gateway-only-ingress", "sso-denial-before-federation")
IDENTITY_FIELDS = ("product", "project", "repository", "team", "policy", "environment", "source_sha")
EXPECTED_PAIRS = 63
EXPECTED_EPIC = 10


def digest(value, size=64):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % size, value) is not None


def reference(value):
    """Publish a re-derivable digest instead of a private identity or address."""
    if value in (None, ""):
        return None
    return "sha256:" + hashlib.sha256(str(value).encode()).hexdigest()


def moment(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def accepted_contract():
    """Read the accepted plan; a changed contract must be reviewed, not rolled up."""
    plan = json.loads(PLAN.read_text())
    pairs = sorted({(story["alias"], acceptance, scenario)
                    for story in plan["stories"]
                    for acceptance, scenario in zip(story["acceptance_ids"],
                                                    story["scenario_ids"], strict=True)})
    epic = sorted({criterion for story in plan["stories"] for criterion in story["epic_criteria"]})
    if (plan.get("requirements_revision") != REVISION or len(pairs) != EXPECTED_PAIRS
            or len(epic) != EXPECTED_EPIC):
        raise SystemExit("accepted R3 story or epic contract changed; review requirements first")
    return pairs, epic


def summary_path(directory, name):
    """Accept the selector's private file name or a prepared per-selector summary."""
    direct = Path(directory) / f"{name}.json"
    if direct.is_file():
        return direct
    candidates = sorted(Path(directory).glob(f"devops-*-{name}.json"))
    return candidates[-1] if candidates else None


def load(path):
    if path is None:
        return None
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def selector_document(directory, name):
    return load(summary_path(directory, name)) or {}


def release_record(path, blockers):
    release = load(path) or {}
    artifacts = release.get("artifacts")
    if (not digest(release.get("source_sha"), 40) or not release.get("deployment_id")
            or not isinstance(artifacts, dict) or set(artifacts) != set(ARTIFACTS)
            or not all(digest(value) for value in artifacts.values())
            or moment(release.get("deployed_at")) is None):
        blockers.append("release identity must pin the source SHA, deployment ID, deployed "
                        "time and all five artifact digests")
        return release, None
    return release, moment(release["deployed_at"])


def selector_summary(directory, name, release, deployed_at, blockers):
    """Keep one selector's attested references; never trust a bare status flag."""
    summary = load(summary_path(directory, name))
    if summary is None:
        blockers.append(f"{name} selector produced no run-bound summary")
        return None
    observed_at = moment(summary.get("observed_at"))
    readbacks = sorted({reference(value) for value in (summary.get("readback_refs") or []) if value})
    record = {
        "selector": name,
        "status": summary.get("status"),
        "qualification_run_id": reference(summary.get("run_id")),
        "evidence_ref": reference(summary.get("evidence_ref")),
        "evidence_sha256": summary.get("evidence_sha256"),
        "observed_at": summary.get("observed_at"),
        "readback_count": len(readbacks),
        "readback_refs": readbacks,
        "artifacts_match_release": summary.get("artifacts") == release.get("artifacts"),
        "deployment_match": summary.get("deployment_id") == release.get("deployment_id"),
    }
    if summary.get("status") != "passed":
        blockers.append(f"{name} selector did not pass against the deployed target")
    if not summary.get("run_id"):
        blockers.append(f"{name} selector summary has no qualification run ID")
    if not digest(summary.get("evidence_sha256")) or not summary.get("evidence_ref"):
        blockers.append(f"{name} selector summary lacks a private evidence digest reference")
    if not readbacks:
        blockers.append(f"{name} selector cites no independent readback")
    if observed_at is None or (deployed_at is not None and not deployed_at <= observed_at):
        blockers.append(f"{name} selector observation is missing, naive or older than the release")
    if not record["artifacts_match_release"]:
        blockers.append(f"{name} selector observed different artifact digests than the release")
    if not record["deployment_match"]:
        blockers.append(f"{name} selector observed another deployment")
    return record


def native_results(directory, blockers):
    """Native provider results must come from real completed jobs, not claims."""
    observed = []
    for name in ("journeys", "context", "portability"):
        results = selector_document(directory, name).get("native_results")
        if not isinstance(results, list) or not results or any(
                not isinstance(item, dict) or not item.get("native_id")
                or not item.get("readback_ref") or item.get("status") != "completed"
                for item in results):
            blockers.append(f"{name} selector reported no completed native provider results")
            continue
        observed.extend({"selector": name, "capability": item.get("capability"),
                         "native_id": reference(item["native_id"]),
                         "readback_ref": reference(item["readback_ref"])}
                        for item in results)
    return observed


def live_checks(directory, release, blockers):
    checks = selector_document(directory, "acceptance").get("live_checks")
    if not isinstance(checks, dict) or set(checks) != set(LIVE_CHECKS):
        blockers.append("both R3 gateway-only SSO live checks are required")
        return {}
    kept = {}
    seen = set()
    for name, check in sorted(checks.items()):
        if (not isinstance(check, dict) or check.get("status") != "passed"
                or not check.get("readback_ref") or check["readback_ref"] in seen
                or check.get("source_sha") != release.get("source_sha")
                or check.get("deployment_id") != release.get("deployment_id")):
            blockers.append(f"live check {name} needs its own passing current readback")
            continue
        seen.add(check["readback_ref"])
        kept[name] = {"status": "passed", "readback_ref": reference(check["readback_ref"]),
                      "source_sha": check["source_sha"],
                      "deployment_id": reference(check["deployment_id"]),
                      "observed_at": check.get("observed_at")}
    return kept


def covered_cases(directory, pairs, epic, blockers):
    summary = selector_document(directory, "acceptance")
    cases = summary.get("cases")
    reported = {}
    if isinstance(cases, list):
        for case in cases:
            if (isinstance(case, dict) and case.get("status") == "passed"
                    and digest(case.get("readback_sha256")) and case.get("native_id")
                    and case.get("scope")):
                reported[(case.get("story"), case.get("acceptance"),
                          case.get("scenario"))] = case["readback_sha256"]
    missing = [list(pair) for pair in pairs if pair not in reported]
    if missing:
        blockers.append(f"{len(missing)} of {len(pairs)} AC/SCN pairs have no passing native evidence")
    if len(set(reported.values())) != len(reported):
        blockers.append("AC/SCN evidence reuses the same readback digest")
    if set(summary.get("epic_criteria") or []) != set(epic):
        blockers.append("the ten epic criteria need independent current observations")
    cleanup = summary.get("cleanup")
    if cleanup != {"status": "confirmed", "owned_absent": True, "retained_unchanged": True}:
        blockers.append("owned cleanup was not independently confirmed")
    return missing, reported, cleanup


def selected_scope(directory, blockers):
    """Two authorized non-ADP projects qualify DA19; the hosting namespace does not."""
    summary = selector_document(directory, "portability")
    projects = summary.get("projects")
    scope = {"project_count": 0, "projects": [], "distinct_fields": [],
             "non_eks_workloads": 0, "workloads": [],
             "cross_account_role": reference(summary.get("cross_account_role")),
             "retained_unchanged": summary.get("retained_unchanged") is True}
    if not isinstance(projects, list) or len(projects) != 2 or any(
            not isinstance(project, dict) for project in projects):
        blockers.append("exactly two selected non-ADP projects are required")
        return scope
    scope["project_count"] = len(projects)
    scope["projects"] = [{field: reference(project.get(field)) for field in IDENTITY_FIELDS}
                         for project in projects]
    scope["workloads"] = sorted({project.get("workload") for project in projects
                                 if project.get("workload")})
    scope["non_eks_workloads"] = len([workload for workload in scope["workloads"]
                                      if workload != "eks"])
    for field in IDENTITY_FIELDS:
        values = [project.get(field) for project in projects]
        if any(value in (None, "", "adp") for value in values) or values[0] == values[1]:
            blockers.append(f"the two selected projects need distinct non-ADP {field} values")
        else:
            scope["distinct_fields"].append(field)
    if not scope["non_eks_workloads"]:
        blockers.append("at least one selected workload must be non-EKS")
    if not scope["cross_account_role"]:
        blockers.append("the selected cross-account resource role is missing")
    if not scope["retained_unchanged"]:
        blockers.append("retained assets were not confirmed unchanged")
    return scope


def context_reuse(directory, blockers):
    reuse = selector_document(directory, "context").get("reuse")
    required = ("result_ref", "publication_ref", "source_ref", "later_decision_ref", "denial_ref")
    if not isinstance(reuse, dict) or any(not reuse.get(field) for field in required):
        blockers.append("later Context reuse needs independent result, publication, source, "
                        "later-decision and denial readbacks")
        return {}
    if len({reuse[field] for field in required}) != len(required):
        blockers.append("later Context reuse cites the same readback more than once")
    return {field: reference(reuse[field]) for field in required}


def two_real_users(directory, blockers):
    summary = selector_document(directory, "recovery")
    users = [user for user in (summary.get("users") or []) if user]
    denied = summary.get("denied_provider_calls")
    if len(set(users)) != 2:
        blockers.append("two real authorized users are required for recovery qualification")
    if not isinstance(denied, int) or denied <= 0:
        blockers.append("denied launches before provider federation were not observed")
    cleanup = summary.get("cleanup")
    if cleanup != {"status": "confirmed", "owned_absent": True, "retained_unchanged": True}:
        blockers.append("recovery cleanup of owned POC routes was not independently confirmed")
    return {"users": len(set(users)), "user_refs": sorted({reference(user) for user in set(users)}),
            "denied_provider_calls": denied, "cleanup": cleanup}


def build(arguments):
    pairs, epic = accepted_contract()
    blockers = []
    release, deployed_at = release_record(arguments.release, blockers)
    summaries = {}
    for name in SELECTORS:
        record = selector_summary(arguments.evidence, name, release, deployed_at, blockers)
        if record is not None:
            summaries[name] = record
    run_ids = {record["qualification_run_id"] for record in summaries.values()
               if record.get("qualification_run_id")}
    if len(run_ids) > 1:
        blockers.append("selectors used different qualification run IDs")
    missing, reported, cleanup = covered_cases(arguments.evidence, pairs, epic, blockers)
    document = {
        "schema": SCHEMA,
        "evidence": EVIDENCE_NAME,
        "story": "DA19",
        "epic": "8865",
        "requirements_revision": REVISION,
        "architecture_revision": "R2",
        "revisions": {
            "source": release.get("source_sha") or os.environ.get("SOURCE_SHA"),
            "definition": os.environ.get("DEFINITION_SHA"),
            "runtime": {"deployment_id": release.get("deployment_id"),
                        "deployed_at": release.get("deployed_at"),
                        "artifacts": release.get("artifacts")},
        },
        "run": {
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "workflow": os.environ.get("GITHUB_WORKFLOW"),
            "workflow_ref": os.environ.get("GITHUB_WORKFLOW_REF"),
            "repository": os.environ.get("GITHUB_REPOSITORY"),
            "job": REQUIRED_JOB,
            "environment": os.environ.get("TARGET_ENVIRONMENT"),
            "qualification_run_id": sorted(run_ids)[0] if len(run_ids) == 1 else None,
        },
        "release_owner": os.environ.get("RELEASE_OWNER") or "DA19",
        "grouped_releases": 1,
        "criteria": {
            "epic": epic,
            "cases": [list(pair) for pair in pairs],
            "case_count": len(pairs),
            "case_evidence": {"/".join(pair): reported[pair] for pair in pairs if pair in reported},
            "missing_cases": missing,
        },
        "live_checks": live_checks(arguments.evidence, release, blockers),
        "scope": selected_scope(arguments.evidence, blockers),
        "context_reuse": context_reuse(arguments.evidence, blockers),
        "recovery": two_real_users(arguments.evidence, blockers),
        "native_results": native_results(arguments.evidence, blockers),
        "cleanup": cleanup,
        "selectors": summaries,
    }
    document["blockers"] = blockers
    document["qualified"] = not blockers
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(description="Emit the DA19 delivery-evidence/v2 record")
    parser.add_argument("--release", required=True, help="published release identity JSON")
    parser.add_argument("--evidence", required=True,
                        help="directory of run-bound private selector summaries")
    parser.add_argument("--output", required=True, help="qualification.json to write")
    parser.add_argument("--report-only", action="store_true",
                        help="write the record and keep blockers open without failing")
    arguments = parser.parse_args(argv)
    document = build(arguments)
    output = Path(arguments.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    for blocker in document["blockers"]:
        print(f"blocker: {blocker}", file=sys.stderr)
    print(f"{EVIDENCE_NAME} {SCHEMA} qualified={document['qualified']} "
          f"cases={document['criteria']['case_count']} blockers={len(document['blockers'])}")
    return 0 if document["qualified"] or arguments.report_only else 1


if __name__ == "__main__":
    raise SystemExit(main())
