"""Documented PR/MR transport and conservative native report collection.

The AWS-published sample qualifies the request transport and journal record type.
It does not publish a complete report or executed-test schema. Unknown report
fields are retained; they never become an invented successful verification.
"""
from hashlib import sha256
import json
import re

import yaml

CONTRACT = "aws-code-risk-mr-v1"
REPORT_TYPE = "release_analysis_report"
DEPTHS = {"static-analysis", "verification-testing"}
ACTIONS = {"BLOCK", "Deploy with Caution", "Standard Deployment", "Request Permissions", "Insufficient Data"}


def description(selection):
    provider = selection["provider"]
    if provider not in {"github", "gitlab"}:
        raise ValueError("unsupported code-review provider")
    item = {"repository": selection["repository"],
            "prNumber" if provider == "github" else "mergeRequestIid": str(selection["change_number"])}
    hostname = selection["hostname"]
    if hostname != ("github.com" if provider == "github" else "gitlab.com"):
        item["hostname"] = hostname
    return json.dumps({"agentInput": {"content": {
        "githubPrContent" if provider == "github" else "gitlabMrContent": [item]}}}, sort_keys=True, separators=(",", ":"))


def validate_selection(selection, options, association):
    if not isinstance(selection, dict) or not isinstance(options.get("code_review"), dict):
        return False
    expected = options["code_review"]
    provider = selection.get("provider")
    native = (association.get("configuration") or {}).get(provider) if isinstance(provider, str) else None
    if not isinstance(native, dict):
        return False
    native_id = native.get("projectId" if provider == "gitlab" else "repoId")
    repository = native.get("projectPath") if provider == "gitlab" else "/".join(
        str(native.get(field, "")) for field in ("owner", "repoName"))
    capabilities = association.get("capabilities") or {}
    return (selection.get("contract") == CONTRACT and provider in {"github", "gitlab"}
            and selection.get("change_number") == expected.get("change_number")
            and type(selection.get("change_number")) is int and selection["change_number"] > 0
            and selection.get("requested_depth") == expected.get("review_depth")
            and selection.get("effective_depth") == expected.get("review_depth") in DEPTHS
            and selection.get("base_revision") == options.get("base_revision")
            and selection.get("head_revision") == options.get("head_revision")
            and all(re.fullmatch(r"[a-f0-9]{40}", str(selection.get(key, ""))) for key in ("base_revision", "head_revision"))
            and options.get("repository_ref", {}).get("record_id") == native_id
            and selection.get("repository") == repository
            and selection.get("hostname") == native.get("instanceIdentifier")
            and association.get("status") == "valid"
            and (capabilities.get("RELEASE_READINESS_REVIEW") or {}).get("enabled") is False
            and (selection["effective_depth"] != "verification-testing"
                 or (capabilities.get("RELEASE_READINESS_REVIEW_AUTOMATED_TESTING") or {}).get("enabled") is True)
            and isinstance(selection.get("depth_policy"), dict)
            and selection["depth_policy"].get("revision") == selection.get("target_revision")
            and bool(re.fullmatch(r"[a-f0-9]{40}", str(selection.get("target_revision", ""))))
            and selection["depth_policy"].get("effective_depth") == selection["effective_depth"])


def effective_depth(raw, *, target_branch):
    """Read a bounded target-branch policy without relying on AWS's fallback."""
    if not isinstance(raw, bytes) or len(raw) > 65536 or not isinstance(target_branch, str) or not target_branch:
        raise ValueError("code_review_depth_policy_unverified")
    try:
        document = yaml.safe_load(raw)
    except (yaml.YAMLError, UnicodeError):
        raise ValueError("code_review_depth_policy_invalid") from None
    if (not isinstance(document, dict) or document.get("version", 1) != 1
            or not isinstance(document.get("reviews"), dict)):
        raise ValueError("code_review_depth_policy_invalid")
    reviews = document["reviews"]
    overrides = reviews.get("overrides", [])
    if not isinstance(overrides, list) or len(overrides) > 100:
        raise ValueError("code_review_depth_policy_invalid")
    for override in overrides:
        if not isinstance(override, dict) or not isinstance(override.get("when"), dict):
            raise ValueError("code_review_depth_policy_invalid")
        # Unknown AWS conditions require qualification instead of an ADP guess.
        when = override["when"]
        if set(when) != {"target_branch"}:
            raise ValueError("code_review_depth_condition_unqualified")
        patterns = when["target_branch"]
        if isinstance(patterns, str):
            patterns = [patterns]
        if not isinstance(patterns, list) or any(not isinstance(p, str) or not p or p.startswith("!") for p in patterns):
            raise ValueError("code_review_depth_policy_invalid")
        if any(branch_matches(target_branch, pattern) for pattern in patterns):
            depth = override.get("review_depth")
            break
    else:
        default = reviews.get("default", {})
        depth = default.get("review_depth") if isinstance(default, dict) else None
    if depth not in DEPTHS:
        raise ValueError("code_review_depth_policy_unverified")
    return {"path": ".aws-code-review.yaml", "sha256": sha256(raw).hexdigest(), "target_branch": target_branch,
            "effective_depth": depth}


def branch_matches(branch, pattern):
    # GitHub Actions glob semantics: * does not cross /; ** does. Do not use
    # regex trigger filters here, nor Python fnmatch's slash-crossing behavior.
    if re.search(r"[?\[\]{}+()]", pattern):
        raise ValueError("code_review_branch_glob_unqualified")
    expression = ""
    index = 0
    while index < len(pattern):
        if pattern[index:index + 2] == "**":
            expression += ".*"
            index += 2
        elif pattern[index] == "*":
            expression += "[^/]*"
            index += 1
        else:
            expression += re.escape(pattern[index])
            index += 1
    return re.fullmatch(expression, branch) is not None


def review_execution(task, lookup=None):
    """Resolve the task's execution without inventing a field in its readback.

    AWS's sample uses ListExecutions(taskId); GetBacklogTask.executionId is
    optional. A complete, exact singleton is required when that field is absent.
    Multiple executions need explicit qualification, never first/latest wins.
    """
    execution = task.get("executionId")
    if execution not in (None, ""):
        if (not isinstance(execution, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", execution)
                or lookup is not None):
            raise ValueError("code_review_execution_unverified")
        return execution
    if (not isinstance(lookup, dict) or set(lookup) != {"agent_space_id", "task_id", "pages"}
            or lookup["agent_space_id"] != task.get("agentSpaceId") or lookup["task_id"] != task.get("taskId")
            or not isinstance(lookup["pages"], list) or not 1 <= len(lookup["pages"]) <= 20):
        raise ValueError("code_review_execution_unverified")
    rows, seen = [], set()
    for index, page in enumerate(lookup["pages"]):
        if not isinstance(page, dict) or not isinstance(page.get("executions"), list) or len(page["executions"]) > 100:
            raise ValueError("code_review_execution_unverified")
        rows.extend(page["executions"])
        token = page.get("nextToken")
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 2048):
            raise ValueError("code_review_execution_unverified")
        if index == len(lookup["pages"]) - 1:
            if token:
                raise ValueError("code_review_execution_unverified")
        elif token is None or token in seen:
            raise ValueError("code_review_execution_unverified")
        seen.add(token)
    if len(rows) != 1:
        raise ValueError("code_review_execution_unverified")
    row = rows[0]
    if (not isinstance(row, dict) or row.get("agentSpaceId") != task.get("agentSpaceId")
            or row.get("agentSubTask") is not False or row.get("parentExecutionId")
            or not isinstance(row.get("executionId"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["executionId"])):
        raise ValueError("code_review_execution_unverified")
    return row["executionId"]


def final_report(records, *, space_id, execution_id):
    reports = {}
    for record in records:
        if (record.get("agentSpaceId") != space_id or record.get("executionId") != execution_id
                or record.get("recordType") != REPORT_TYPE or not record.get("recordId")):
            raise ValueError("code_review_report_identity_mismatch")
        content = record.get("content")
        if isinstance(content, str):
            if len(content.encode()) > 4 * 1024 * 1024:
                raise ValueError("code_review_report_too_large")
            content = json.loads(content)
        if not isinstance(content, dict) or content.get("type") != REPORT_TYPE or not isinstance(content.get("report"), dict):
            raise ValueError("code_review_report_schema_unqualified")
        report = content["report"]
        if report.get("recommendedAction") not in ACTIONS or not isinstance(report.get("risks"), list):
            raise ValueError("code_review_report_schema_unqualified")
        digest = sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        reports[digest] = {"record_id": record["recordId"], "sha256": digest, "report": report}
    if len(reports) != 1:
        raise ValueError("code_review_report_missing" if not reports else "code_review_report_finality_unqualified")
    return next(iter(reports.values()))


def normalized_findings(report, *, repository_ref):
    findings = []
    for index, risk in enumerate(report["risks"]):
        if not isinstance(risk, dict) or not isinstance(risk.get("title"), str) or not risk["title"].strip():
            raise ValueError("code_review_risk_schema_unqualified")
        description_text = risk.get("description")
        claim = risk["title"] + (": " + description_text if isinstance(description_text, str) and description_text else "")
        digest = sha256(json.dumps(risk, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        findings.append({"native_id": f"code-risk-{index}-{digest[:16]}", "kind": "code_change_risk", "claim": claim,
                         "provider_severity": str(risk.get("severity") or "UNKNOWN").upper(),
                         "validation": "unverified", "source_refs": [repository_ref], "evidence": [], "locations": [],
                         "provider_detail": risk})
    return findings
