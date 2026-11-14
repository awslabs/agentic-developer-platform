"""Independently measure pinned inputs; no producer emits a criterion verdict."""

import ast
import base64
import binascii
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import source_reader


DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SOURCE_SHA = re.compile(r"[0-9a-f]{40}\Z")
MAPPING_PATH = "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
STORY_COUNTS = {"S01": 3, "S02": 5, "S03": 3, "S04": 3, "S05": 3, "S06": 3,
                "S07": 4, "S08": 3, "S09": 3, "S10": 4, "S11": 4, "S12": 3, "S13": 3, "S14": 5}
SCENARIO_PATH = re.compile(
    r"(?:modules/insights/tests/devlake_poc|tests/e2e/product_onboarding)/test_[a-z0-9_]+\.py\Z"
)
SCENARIO_SELECTOR = re.compile(r"test_[a-z0-9_]+\Z")


def _github_content(metadata):
    """GitHub wraps Contents API base64 in lines; other invalid bytes still fail."""
    content = metadata["content"]
    if not isinstance(content, str):
        raise ValueError("invalid GitHub content encoding")
    return base64.b64decode(content.replace("\r", "").replace("\n", ""), validate=True)


def _unconditional_skip(node):
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(node, ast.Call) and isinstance(target, ast.Attribute) and target.attr == "parametrize":
        owner = target.value
        return (isinstance(owner, ast.Attribute) and owner.attr == "mark"
                and isinstance(owner.value, ast.Name) and owner.value.id == "pytest"
                and len(node.args) >= 2 and isinstance(node.args[1], (ast.List, ast.Tuple))
                and not node.args[1].elts)

    if isinstance(node, ast.Call) and isinstance(target, ast.Attribute) and target.attr == "skipif":
        condition = node.args[0] if node.args else next(
            (keyword.value for keyword in node.keywords if keyword.arg == "condition"), None)
        return isinstance(condition, ast.Constant) and condition.value in (True, "True") and (
            isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name) and
            target.value.value.id == "pytest" and target.value.attr == "mark")
    if not isinstance(target, ast.Attribute) or target.attr not in ("skip", "xfail"):
        return False
    owner = target.value
    return (isinstance(owner, ast.Name) and owner.id == "pytest" or
            isinstance(owner, ast.Attribute) and owner.attr == "mark" and
            isinstance(owner.value, ast.Name) and owner.value.id == "pytest")


def require_scenario_selector(functions, selector, label="accepted scenario selector"):
    """Reject missing, skipped and empty source selectors before listing producers."""
    if selector not in functions:
        raise ValueError(f"{label} is missing from pinned source")
    body = functions[selector].body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and
            isinstance(body[0].value.value, str)):
        body = body[1:]
    if not body:
        raise ValueError(f"{label} is a placeholder")
    statement = body[0]
    if (any(_unconditional_skip(decorator) for decorator in functions[selector].decorator_list) or
            any((isinstance(item, ast.Expr) and _unconditional_skip(item.value)) or
                (isinstance(item, ast.Raise) and isinstance(item.exc, ast.Name) and
                 item.exc.id == "NotImplementedError")
                for item in body) or
            len(body) == 1 and
            (isinstance(statement, (ast.Pass, ast.Return)) or
             (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and
              statement.value.value is Ellipsis) or
             (isinstance(statement, ast.Raise) and isinstance(statement.exc, ast.Name) and
              statement.exc.id == "NotImplementedError"))):
        raise ValueError(f"{label} is a placeholder")


def _pinned_scenario_selectors(rows, revision, request):
    sources = {}
    observed = []
    for row in rows:
        kind = row.get("scenario_kind")
        if kind == "manual":
            continue
        if kind not in ("automatic-e2e", "automatic-integration"):
            raise ValueError("accepted scenario type is unsupported")
        reference = row.get("scenario_reference")
        if not isinstance(reference, str) or reference.count("::") != 1:
            raise ValueError("accepted scenario selector is missing from pinned source")
        path, selector = reference.split("::")
        if not SCENARIO_PATH.fullmatch(path) or not SCENARIO_SELECTOR.fullmatch(selector):
            raise ValueError("accepted scenario selector is missing from pinned source")
        if path not in sources:
            try:
                response = request(f"repos/{source_reader.REPOSITORY}/contents/{path}?ref={revision}")
                if not isinstance(response, bytes) or len(response) > source_reader.MAX_RECEIPT_BYTES:
                    raise ValueError("unbounded scenario source")
                metadata = json.loads(response)
                if not isinstance(metadata, dict):
                    raise ValueError("scenario source metadata differs")
                content = _github_content(metadata)
                if (metadata.get("type") != "file" or metadata.get("path") != path or
                        metadata.get("encoding") != "base64" or
                        type(metadata.get("size")) is not int or metadata["size"] != len(content) or
                        len(content) > source_reader.MAX_RECEIPT_BYTES or
                        metadata.get("sha") != hashlib.sha1(
                            f"blob {len(content)}\0".encode() + content, usedforsecurity=False).hexdigest()):
                    raise ValueError("scenario source metadata differs")
                tree = ast.parse(content.decode("utf-8"))
            except (OSError, TypeError, ValueError, KeyError, UnicodeError, SyntaxError,
                    binascii.Error) as error:
                raise ValueError("accepted scenario source is unavailable or changed") from error
            functions = {node.name: node for node in tree.body
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            sources[path] = functions, hashlib.sha256(content).hexdigest()
        functions, source_digest = sources[path]
        require_scenario_selector(functions, selector)
        observed.append((row["criterion_id"], path, selector, source_digest))
    if len(observed) != 39:
        raise ValueError("accepted scenario inventory is incomplete")
    return hashlib.sha256(json.dumps(observed, separators=(",", ":")).encode()).hexdigest()


def acceptance_inventory_snapshot(revision, accepted_digest, bindings, plan_binding, cutoff_at,
                                  request=source_reader._github):
    """Read the original AC/SCN inventory at the plan-selected source revision."""
    if (not isinstance(revision, str) or not SOURCE_SHA.fullmatch(revision) or
            not isinstance(accepted_digest, str) or not DIGEST.fullmatch(accepted_digest) or
            not isinstance(bindings, list) or not bindings):
        raise ValueError("accepted acceptance mapping pins are incomplete")
    if plan_binding != {"source_revision": revision, "mapping_sha256": accepted_digest}:
        raise ValueError("accepted acceptance mapping plan binding differs")
    try:
        cutoff = datetime.fromisoformat(cutoff_at)
        if cutoff.tzinfo is None:
            raise ValueError("naive cutoff")
    except (ValueError, TypeError) as error:
        raise ValueError("accepted acceptance mapping cutoff is incomplete") from error
    try:
        raw = request(f"repos/{source_reader.REPOSITORY}/contents/{MAPPING_PATH}?ref={revision}")
        if not isinstance(raw, bytes) or len(raw) > source_reader.MAX_RECEIPT_BYTES:
            raise ValueError("unbounded mapping")
        response = json.loads(raw)
        content = _github_content(response)
        if (response.get("type") != "file" or response.get("path") != MAPPING_PATH or
                response.get("encoding") != "base64" or
                type(response.get("size")) is not int or response["size"] != len(content) or
                len(content) > source_reader.MAX_RECEIPT_BYTES or
                response.get("sha") != hashlib.sha1(
                    f"blob {len(content)}\0".encode() + content, usedforsecurity=False).hexdigest()):
            raise ValueError("mapping metadata")
        mapping = json.loads(content)
    except (OSError, TypeError, ValueError, KeyError, UnicodeError, binascii.Error) as error:
        raise ValueError("accepted acceptance mapping source is unavailable") from error
    if hashlib.sha256(content).hexdigest() != accepted_digest:
        raise ValueError("accepted acceptance mapping revision changed")
    rows = mapping.get("criteria") if isinstance(mapping, dict) else None
    expected = {f"{story}-AC-{number:02}" for story, count in STORY_COUNTS.items()
                for number in range(1, count + 1)}
    if (not isinstance(rows, list) or len(rows) != len(expected) or
            {row.get("criterion_id") for row in rows if isinstance(row, dict)} != expected or
            any(not isinstance(row, dict) or row.get("criterion_id") !=
                    f"{row.get('story')}-{row.get('acceptance_id')}" or
                    row.get("scenario_id") != f"SCN-{row['criterion_id'][-2:]}" or
                    type(row.get("issue")) is not int or row["issue"] < 1
                    for row in rows)):
        raise ValueError("accepted acceptance mapping inventory is incomplete")
    issue_numbers = {row["issue"] for row in rows}
    if (any(not isinstance(binding, dict) or type(binding.get("issue_number")) is not int
            for binding in bindings) or
            {binding["issue_number"] for binding in bindings} != issue_numbers or
            len(bindings) != len(issue_numbers)):
        raise ValueError("accepted issue bindings differ from acceptance mapping")
    supplements = {
        "S14-AC-01": {"EC-08"}, "S14-AC-02": {"EC-08"},
        "S14-AC-03": {"EC-09"}, "S14-AC-04": {"EC-11"},
        "S14-AC-05": {"EC-08", "EC-09", "EC-11"},
    }
    if any(row.get("issue") != 9449 or row.get("scenario_kind") != "automatic-integration" or
           row.get("status") != "not-run" or set(row.get("epic_criteria", [])) != supplements[row["criterion_id"]]
           for row in rows if row["story"] == "S14"):
        raise ValueError("S14 supplements differ from accepted not-run mapping")
    selectors_digest = _pinned_scenario_selectors([row for row in rows if row["story"] != "S14"], revision, request)
    return {"scope": "pinned-acceptance-mapping-readback", "source_revision": revision,
            "mapping_sha256": accepted_digest, "criterion_count": len(rows),
            "pilot_criterion_count": len(rows) - STORY_COUNTS["S08"],
            "plan_binding_sha256": hashlib.sha256(json.dumps(
                plan_binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "selector_count": 39, "selectors_sha256": selectors_digest}


def human_decisions(config, read):
    """Measure a complete time-bounded human ledger without publishing its identities."""
    try:
        started = datetime.fromisoformat(config["window_started_at"])
        ended = datetime.fromisoformat(config["window_ended_at"])
        if (started.tzinfo is None or ended.tzinfo is None or
                not timedelta(0) < ended - started <= timedelta(days=7)):
            raise ValueError("invalid window")
        started = started.astimezone(UTC)
        ended = ended.astimezone(UTC)
        flow_id = config["flow_id"]
        if not isinstance(flow_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", flow_id):
            raise ValueError("invalid flow")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("pinned human-decision window is incomplete") from error
    if ended > datetime.now(UTC):
        raise ValueError("human-decision ledger window has not ended")
    url = (config["url"].rstrip("/") + "/api/orchestration/flows/" + quote(flow_id, safe="") +
           "/human-decisions?started_at=" + quote(started.isoformat(), safe="") +
           "&ended_at=" + quote(ended.isoformat(), safe=""))
    document, digest = read(url, config["authorization"], config["allowed_hosts"])
    rows = document.get("decisions") if isinstance(document, dict) else None
    if (not isinstance(document, dict) or document.get("scope") != "human-decision-ledger-v1" or
            document.get("flow_id") != flow_id or document.get("complete") is not True or
            document.get("started_at") != started.isoformat() or
            document.get("ended_at") != ended.isoformat() or
            not isinstance(rows, list) or len(rows) > 500 or
            not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
        raise ValueError("human-decision ledger is missing, foreign or truncated")
    seen = set()
    positions = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or
                not re.fullmatch(r"[0-9a-f-]{36}", row["id"]) or
                row["id"] in seen or
                (row.get("node_id") is not None and
                 (not isinstance(row["node_id"], str) or
                  not re.fullmatch(r"[0-9a-f-]{36}", row["node_id"]))) or
                not isinstance(row.get("kind"), str) or
                not re.fullmatch(r"[a-z_]{1,32}", row["kind"])):
            raise ValueError("human-decision ledger contains invalid decisions")
        try:
            moment = datetime.fromisoformat(row["created_at"])
        except (KeyError, ValueError, TypeError) as error:
            raise ValueError("human-decision ledger contains invalid dates") from error
        if moment.tzinfo is None or not started <= moment < ended:
            raise ValueError("human-decision ledger contains out-of-window decisions")
        seen.add(row["id"])
        positions.append((moment, row["id"]))
    if positions != sorted(positions):
        raise ValueError("human-decision ledger is out of order")
    confirmation, confirmation_digest = read(url, config["authorization"], config["allowed_hosts"])
    if confirmation != document or confirmation_digest != digest:
        raise ValueError("human-decision ledger changed during readback")
    return {"scope": "bounded-human-decision-measurement", "decision_count": len(rows),
            "ledger_sha256": digest}


def requirements_snapshot(bindings, cutoff_at, request=source_reader._github):
    """Read source-owned issue bodies at the revisions pinned by the accepted plan."""
    try:
        cutoff = datetime.fromisoformat(cutoff_at)
        if cutoff.tzinfo is None:
            raise ValueError("naive cutoff")
    except (TypeError, ValueError) as error:
        raise ValueError("requirements launch cutoff is incomplete") from error
    if (not isinstance(bindings, list) or not 1 <= len(bindings) <= 50 or
            any(not isinstance(binding, dict) or type(binding.get("issue_number")) is not int or
                binding["issue_number"] < 1 or not isinstance(binding.get("body_sha256"), str) or
                not DIGEST.fullmatch(binding["body_sha256"])
                for binding in bindings)):
        raise ValueError("accepted requirements snapshot is incomplete")
    numbers = [binding["issue_number"] for binding in bindings]
    if len(numbers) != len(set(numbers)):
        raise ValueError("accepted requirements snapshot repeats an issue")
    observed = []
    for binding in sorted(bindings, key=lambda item: item["issue_number"]):
        try:
            raw = request(f"repos/{source_reader.REPOSITORY}/issues/{binding['issue_number']}")
            if not isinstance(raw, bytes) or len(raw) > source_reader.MAX_RECEIPT_BYTES:
                raise ValueError("requirements response exceeds the source bound")
            issue = json.loads(raw)
        except (ValueError, TypeError, UnicodeError, KeyError, OSError) as error:
            raise ValueError("independent requirements source is unavailable") from error
        if (not isinstance(issue, dict) or type(issue.get("number")) is not int or
                issue["number"] != binding["issue_number"] or
                issue.get("repository_url") != f"https://api.github.com/repos/{source_reader.REPOSITORY}" or
                issue.get("state") not in ("open", "closed") or
                "pull_request" in issue or not isinstance(issue.get("body"), str) or not issue["body"]):
            raise ValueError("independent requirements source differs from accepted issues")
        if hashlib.sha256(issue["body"].encode()).hexdigest() != binding["body_sha256"]:
            raise ValueError("accepted requirement revision changed")
        observed.append((binding["issue_number"], binding["body_sha256"], hashlib.sha256(raw).hexdigest()))
    for binding, (_, _, issue_digest) in zip(
            sorted(bindings, key=lambda item: item["issue_number"]), observed, strict=True):
        try:
            confirmation = request(f"repos/{source_reader.REPOSITORY}/issues/{binding['issue_number']}")
        except (OSError, TypeError, ValueError) as error:
            raise ValueError("independent requirements confirmation is unavailable") from error
        if (not isinstance(confirmation, bytes) or len(confirmation) > source_reader.MAX_RECEIPT_BYTES or
                hashlib.sha256(confirmation).hexdigest() != issue_digest):
            raise ValueError("accepted requirements changed during readback")
    return {"scope": "pinned-requirements-readback", "issue_count": len(observed),
            "snapshot_sha256": hashlib.sha256(json.dumps(observed, separators=(",", ":")).encode()).hexdigest()}


def accepted_requirement_revisions(plan_document, bindings):
    """Bind selected issue revisions across all of their accepted plan stages."""
    nodes = plan_document.get("nodes") if isinstance(plan_document, dict) else None
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 200:
        raise ValueError("accepted plan requirement inventory is missing")
    selected = [(binding["issue_number"], binding["body_sha256"])
                for binding in sorted(bindings, key=lambda item: item["issue_number"])]
    if len(selected) != len(set(number for number, _ in selected)):
        raise ValueError("accepted plan requirement revision differs from campaign")
    required = {str(number) for number, _ in selected}
    revisions = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("accepted plan requirement inventory is invalid")
        reference = node.get("issue_ref")
        if reference not in required:
            continue
        if (node.get("repository_identity") != source_reader.REPOSITORY or
                not isinstance(node.get("requirement_revision"), str) or
                not DIGEST.fullmatch(node["requirement_revision"]) or
                (reference in revisions and revisions[reference] != node["requirement_revision"])):
            raise ValueError("accepted plan requirement revision is missing or conflicting")
        revisions[reference] = node["requirement_revision"]
    if any(revisions.get(str(number)) != digest for number, digest in selected):
        raise ValueError("accepted plan requirement revision differs from campaign")
    return hashlib.sha256(json.dumps(selected, separators=(",", ":")).encode()).hexdigest()
