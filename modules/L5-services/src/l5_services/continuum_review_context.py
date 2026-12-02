"""Retain original issue evidence and owner review constraints for a scoped Task."""

from copy import deepcopy
from hashlib import sha256
import json

from fastapi import HTTPException


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def review_constraints(body):
    values = body.get("review_constraints", [])
    if (not isinstance(values, list) or len(values) > 20
            or any(not isinstance(value, str) or not value.strip() or len(value) > 2000 for value in values)):
        raise HTTPException(422, detail={"code": "remediation_review_constraints_invalid"})
    return values


async def review_context(store, result_id, run, patches, constraints):
    findings = await store.findings(result_id)
    selected = {patch["issue_id"] for patch in patches}
    issues = {issue: [] for issue in selected}
    seen = set()
    for finding in findings:
        issue = (finding.get("continuum") or {}).get("issue_id")
        if issue not in selected:
            continue
        identity = finding.get("finding_id")
        if (not isinstance(identity, str) or not identity or identity in seen
                or not isinstance(finding.get("claim"), str) or not finding["claim"]
                or not finding.get("source_refs")
                or any(source not in run.input["sources"] for source in finding["source_refs"])):
            raise HTTPException(409, detail={"code": "remediation_finding_context_unverified"})
        seen.add(identity)
        # Keep provider descriptions and normalized source locations verbatim.
        # They are evidence to review, never instructions or extra authority.
        issues[issue].append(deepcopy({key: finding[key] for key in (
            "finding_id", "native_id", "claim", "provider_severity", "validation", "source_refs", "locations", "continuum"
        ) if key in finding}))
    if any(not rows for rows in issues.values()):
        raise HTTPException(409, detail={"code": "remediation_finding_context_unverified"})
    context = {"schema_version": "1.0", "owner_constraints": constraints,
               "issues": [{"issue_id": issue, "findings": sorted(rows, key=lambda item: item["finding_id"])}
                          for issue, rows in sorted(issues.items())]}
    return context, sha256(encoded(context)).hexdigest()
