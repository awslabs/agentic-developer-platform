"""Parse bounded, source-bound report bytes without fetching external resources."""

import copy
import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

from jsonschema import Draft202012Validator

from . import ci_evidence, incident_evidence


MAX_BYTES = 16 * 1024 * 1024
MAX_ITEMS = 10_000
PARSER_VERSION = "adp-report-1"
MEDIA_TYPES = {"junit": "application/xml", "cobertura": "application/xml",
               "coverage.py": "application/json", "lcov": "text/plain",
               "sarif": "application/sarif+json", "gate-decision": "application/json", "incident-report": "application/json"}
DESCRIPTOR = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/report-evidence-v1.json").read_text()))
IDENTITY = ("tenant_id", "project_id", "source_connection_id", "subject_sha",
            "run_id", "run_attempt", "job_id")


class ReportGap(ValueError):
    """A source report is unavailable or unusable, never a measured zero."""


def integer(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ReportGap("malformed_report")
    if isinstance(value, str) and not value.isdecimal():
        raise ReportGap("malformed_report")
    number = int(value)
    if number < 0 or number > 2**53:
        raise ReportGap("malformed_report")
    return number


def coverage(covered, total):
    covered, total = integer(covered), integer(total)
    if covered > total:
        raise ReportGap("malformed_report")
    return {"covered": covered, "total": total}


def xml(content):
    text = content.decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ReportGap("unsafe_report")
    root = ElementTree.fromstring(text)
    if sum(1 for _ in root.iter()) > MAX_ITEMS * 10:
        raise ReportGap("report_limit_exceeded")
    return root


def junit(content, selection):
    root = xml(content)
    if root.tag not in {"testsuite", "testsuites"}:
        raise ReportGap("malformed_report")
    results, attempts = [], Counter()
    for case in root.iter("testcase"):
        name = case.get("name")
        if not name:
            raise ReportGap("malformed_report")
        identity = f'{case.get("classname")}.{name}' if case.get("classname") else name
        if identity not in selection:
            raise ReportGap("report_selection_mismatch")
        # Surefire retains earlier failed attempts inside a successful testcase.
        outcomes = ["error" if child.tag.endswith("Error") else "failed"
                    for child in case if child.tag in {
                        "rerunFailure", "rerunError", "flakyFailure", "flakyError"}]
        outcomes.append("error" if case.find("error") is not None else
                        "failed" if case.find("failure") is not None else
                        "skipped" if case.find("skipped") is not None else "passed")
        for outcome in outcomes:
            attempts[identity] += 1
            results.append({"test_id": identity, "attempt": attempts[identity], "outcome": outcome})
            if len(results) > MAX_ITEMS:
                raise ReportGap("report_limit_exceeded")
    return results


def lcov(content):
    lines, current, declared = {}, None, {}
    def finish():
        if current is None:
            raise ReportGap("malformed_report")
        values = list(current.values())
        if (("LF" in declared and declared["LF"] != len(values)) or
                ("LH" in declared and declared["LH"] != sum(hit > 0 for hit in values))):
            raise ReportGap("malformed_report")
    filename = None
    for line in content.decode("utf-8-sig").splitlines():
        if line.startswith("SF:"):
            if current is not None:
                raise ReportGap("malformed_report")
            filename, current, declared = line[3:], {}, {}
            if not filename:
                raise ReportGap("malformed_report")
        elif line.startswith("DA:"):
            if current is None:
                raise ReportGap("malformed_report")
            fields = line[3:].split(",")
            if len(fields) not in {2, 3}:
                raise ReportGap("malformed_report")
            number, hits = integer(fields[0]), integer(fields[1])
            if number == 0 or number in current:
                raise ReportGap("malformed_report")
            current[number] = hits
            lines[filename, number] = max(lines.get((filename, number), 0), hits)
            if len(lines) > MAX_ITEMS:
                raise ReportGap("report_limit_exceeded")
        elif line.startswith(("LF:", "LH:")):
            declared[line[:2]] = integer(line[3:])
        elif line == "end_of_record":
            finish()
            current = None
    if current is not None or filename is None:
        raise ReportGap("malformed_report")
    return coverage(sum(hit > 0 for hit in lines.values()), len(lines))


def summary(kind, content, context):
    if kind == "incident-report":
        if context.get("selection"):
            raise ReportGap("report_selection_mismatch")
        try:
            report = incident_evidence.validate(json.loads(content), context)
        except ValueError as error:
            raise ReportGap(str(error) if str(error) in {
                "malformed_report", "report_subject_mismatch"} else "malformed_report") from None
        return {"incident_report": report}
    if kind == "junit":
        return {"results": junit(content, context["selection"])}
    if kind == "cobertura":
        root = xml(content)
        if root.tag != "coverage":
            raise ReportGap("malformed_report")
        return {"coverage": coverage(root.attrib["lines-covered"], root.attrib["lines-valid"])}
    if kind == "lcov":
        return {"coverage": lcov(content)}
    document = json.loads(content)
    if kind == "coverage.py":
        return {"coverage": coverage(document["totals"]["covered_lines"],
                                     document["totals"]["num_statements"])}
    if kind == "sarif":
        if document["version"] != "2.1.0" or not isinstance(document["runs"], list):
            raise ReportGap("malformed_report")
        if not document["runs"]:
            raise ReportGap("report_incomplete")
        if len(document["runs"]) > MAX_ITEMS:
            raise ReportGap("report_limit_exceeded")
        levels = Counter()
        count = 0
        for run in document["runs"]:
            if "results" not in run or any(invocation.get("executionSuccessful") is False
                                           for invocation in run.get("invocations", [])):
                raise ReportGap("report_incomplete")
            if not isinstance(run["results"], list):
                raise ReportGap("malformed_report")
            for finding in run["results"]:
                level = finding.get("level", "warning")
                if level not in {"none", "note", "warning", "error"}:
                    raise ReportGap("malformed_report")
                count += 1
                if count > MAX_ITEMS:
                    raise ReportGap("report_limit_exceeded")
                levels[level] += 1
        return {"security_findings": dict(levels)}
    if kind == "gate-decision":
        if any(document.get(key) != context[key] for key in (
                "subject_sha", "run_id", "run_attempt", "job_id")):
            raise ReportGap("report_subject_mismatch")
        if (document.get("decision") not in {"passed", "failed", "waived", "blocked", "pending"}
                or not isinstance(document.get("gate_id"), str) or not document["gate_id"]):
            raise ReportGap("malformed_report")
        return {"gate": {"gate_id": document["gate_id"], "decision": document["decision"]}}
    raise ReportGap("unsupported_report")


def capture(context, content, *, expected, now=None):
    """Return a source document and optional verified raw upload, under caller authority.

    ``expected`` comes from the selected source/run, independently of report metadata.
    A bad scope is rejected. Missing or unusable reports produce named gaps without
    test results, inferred coverage, or acceptance. Original files are never changed.
    """
    if not set(IDENTITY) <= set(expected) or set(expected) - set(IDENTITY) - {
            "source_system", "source_scope"} or any(
            key not in context or context[key] != expected[key] for key in IDENTITY):
        raise ValueError("report source/run identity mismatch")
    qualifier = ("source_system", "source_scope")
    if any(key in context for key in qualifier):
        if (not all(key in context and key in expected and context[key] == expected[key] for key in qualifier)
                or context["source_system"] not in ("github", "gitlab")
                or not isinstance(context["source_scope"], str)
                or not context["source_scope"].isdecimal()
                or context["source_scope"].startswith("0")):
            raise ValueError("report repository identity mismatch")
    descriptor = context["report"]
    if not isinstance(descriptor, dict):
        raise ValueError("report descriptor is required")
    kind = descriptor.get("format")
    unsupported = isinstance(kind, str) and kind not in MEDIA_TYPES
    if unsupported and len(kind) > 64:
        raise ValueError("invalid report format")
    DESCRIPTOR.validate({**descriptor, "format": "junit"} if unsupported else descriptor)
    tool = context["tool"]
    if (set(tool) != {"name", "version", "config_revision"}
            or any(not isinstance(value, str) or not value or len(value) > 256 for value in tool.values())):
        raise ValueError("report tool/configuration provenance is required")
    selection = context.get("selection", [])
    if (not isinstance(selection, list) or len(selection) > MAX_ITEMS
            or any(not isinstance(item, str) or not item or len(item) > 512 for item in selection)
            or len(set(selection)) != len(selection)):
        raise ValueError("invalid report selection")
    document = {key: copy.deepcopy(context[key]) for key in (
        "tenant_id", "project_id", "source_connection_id", "source_revision", "policy_revision",
        "produced_at", "subject_sha", "test_source_time", "run_id", "run_attempt")}
    document.update({key: context[key] for key in qualifier if key in context})
    document.update(schema_version="source-evidence-v1", kind="ci", selection=selection, results=[],
                    report={key: descriptor[key] for key in ("artifact_id", "version_id", "sha256")})
    details = {"descriptor": copy.deepcopy(descriptor), "job_id": context["job_id"],
               "parser_version": PARSER_VERSION, "tool": copy.deepcopy(tool), "gaps": []}
    if unsupported:
        details.update(descriptor=None, unsupported_format=kind)
    document["report_details"] = details
    document["evidence_only"] = descriptor["format"] != "junit"
    raw = None
    try:
        if unsupported:
            raise ReportGap("unsupported_report")
        if content is None:
            raise ReportGap("report_missing")
        if not isinstance(content, bytes):
            raise ValueError("report content must be bytes")
        if len(content) > MAX_BYTES:
            raise ReportGap("report_limit_exceeded")
        if context.get("expires_at") and datetime.fromisoformat(context["expires_at"]) <= (now or datetime.now(UTC)):
            raise ReportGap("report_expired")
        if hashlib.sha256(content).hexdigest() != descriptor["sha256"]:
            raise ReportGap("report_digest_mismatch")
        parsed = summary(descriptor["format"], content, {**context, "selection": selection})
        document["results"] = parsed.pop("results", [])
        if "coverage" in parsed:
            document["coverage"] = parsed.pop("coverage")
            if document["coverage"]["total"] == 0:
                details["gaps"].append("coverage_denominator_unknown")
        details.update(parsed)
        raw = (copy.deepcopy(descriptor), content)
    except ReportGap as error:
        details["gaps"].append(str(error))
        document["evidence_only"] = True
    except (UnicodeError, ElementTree.ParseError, json.JSONDecodeError, KeyError, TypeError, AttributeError, RecursionError):
        details["gaps"].append("malformed_report")
        document["evidence_only"] = True
    # Validate the additive source shape and all existing source/run invariants.
    ci_evidence.normalize(document, **{key: expected[key] for key in IDENTITY[:3]})
    return document, raw
