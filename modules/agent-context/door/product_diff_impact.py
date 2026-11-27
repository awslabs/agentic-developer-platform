"""Map a bounded unified diff to symbols in pinned Product publications."""

from __future__ import annotations

import re

import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Parser

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
FUNCTIONS = {"function_definition", "function_declaration", "function_expression",
             "generator_function", "generator_function_declaration", "method_definition",
             "arrow_function", "lambda"}


def _tree(path: str, content: bytes):
    suffix = path.rsplit(".", 1)[-1]
    if suffix == "py":
        language = tree_sitter_python.language()
    elif suffix in {"ts", "js", "mts", "cts", "mjs", "cjs"}:
        language = tree_sitter_typescript.language_typescript()
    elif suffix in {"tsx", "jsx"}:
        language = tree_sitter_typescript.language_tsx()
    else:
        return None
    root = Parser(Language(language)).parse(content).root_node
    return None if root.has_error else root


def _path(value: str, prefix: str) -> str | None:
    if not value.startswith(prefix):
        return None
    path = value[len(prefix):]
    if not path or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    return path


def parse_diff(diff: str) -> list[dict]:
    """Reject malformed or unsupported hunks instead of silently losing edits."""
    if not isinstance(diff, str) or not diff or len(diff.encode("utf-8")) > 32768:
        raise ValueError("Diff must be UTF-8 text of at most 32 KiB")
    changes: list[dict] = []
    current = None
    old_line = new_line = old_end = new_end = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            if in_hunk and (old_line != old_end or new_line != new_end):
                raise ValueError("Incomplete diff hunk")
            parts = line.split(" ")
            if len(parts) != 4:
                raise ValueError("Unsupported diff path")
            old_path, new_path = _path(parts[2], "a/"), _path(parts[3], "b/")
            if old_path is None or new_path is None:
                raise ValueError("Unsupported diff path")
            current = {"old_path": old_path, "new_path": new_path,
                       "old_lines": set(), "new_lines": set(),
                       "old_fragments": {}, "new_fragments": {}, "unsupported": None}
            changes.append(current)
            in_hunk = False
        elif line.startswith("@@ "):
            if current is None or in_hunk and (old_line != old_end or new_line != new_end):
                raise ValueError("Incomplete diff hunk")
            match = HUNK.match(line)
            if not match:
                raise ValueError("Invalid diff hunk")
            old_line, old_count, new_line, new_count = match.groups()
            old_line, new_line = int(old_line), int(new_line)
            old_end = old_line + int(old_count or 1)
            new_end = new_line + int(new_count or 1)
            in_hunk = True
        elif current is not None and not in_hunk and line.startswith(("--- ", "+++ ")):
            prefix = "a/" if line.startswith("--- ") else "b/"
            expected = current["old_path"] if prefix == "a/" else current["new_path"]
            value = line[4:]
            if value != "/dev/null" and _path(value, prefix) != expected:
                raise ValueError("Diff path does not match file header")
        elif current is not None and not in_hunk and line.startswith(("rename from ", "rename to ")):
            expected = current["old_path"] if line.startswith("rename from ") else current["new_path"]
            if line.split(" ", 2)[2] != expected:
                raise ValueError("Diff rename does not match file header")
        elif current is not None and line.startswith(("Binary files ", "GIT binary patch")):
            current["unsupported"] = "binary_diff"
        elif in_hunk and line.startswith(("+", "-", " ")):
            if line.startswith("+"):
                current["new_lines"].add(new_line)
                current["new_fragments"][new_line] = line[1:]
                new_line += 1
            elif line.startswith("-"):
                current["old_lines"].add(old_line)
                current["old_fragments"][old_line] = line[1:]
                old_line += 1
            else:
                current["old_fragments"][old_line] = line[1:]
                current["new_fragments"][new_line] = line[1:]
                old_line += 1
                new_line += 1
            if old_line > old_end or new_line > new_end:
                raise ValueError("Diff hunk exceeds declared range")
        elif in_hunk and line != "\\ No newline at end of file":
            raise ValueError("Invalid diff hunk body")
    if not changes or not any(change["old_lines"] or change["new_lines"]
                              or change["old_path"] != change["new_path"] or change["unsupported"]
                              for change in changes):
        raise ValueError("Diff has no changed lines")
    if in_hunk and (old_line != old_end or new_line != new_end):
        raise ValueError("Incomplete diff hunk")
    return changes


def _indexed_file(publication: dict, path: str) -> bytes | None:
    files = [record for record in publication["records"] if record["kind"] == "entity"
             and record["payload"].get("type") == "file" and record["payload"].get("file") == path]
    if len(files) != 1 or len(files[0]["evidence_refs"]) != 1:
        return None
    reference = files[0]["evidence_refs"][0]
    content = publication["source_bytes"]
    if isinstance(content, dict):
        content = content.get(
            tuple(reference[key] for key in ("bucket", "object_key", "version_id", "sha256"))
        )
        if content is None:
            return None
    return content[reference["start"] : reference["end"]]


def _symbols_by_line(publication: dict, path: str, lines: set[int]) -> dict[int, list[dict]]:
    """Find definitions enclosing each changed line, retaining unmapped locations."""
    by_line = {line: [] for line in lines}
    content = _indexed_file(publication, path)
    if content is None:
        return by_line
    files = [record for record in publication["records"] if record["kind"] == "entity"
             and record["payload"].get("type") == "file" and record["payload"].get("file") == path]
    start = files[0]["evidence_refs"][0]["start"]
    root = _tree(path, content)
    if root is None:
        return by_line
    symbols = {record["evidence_refs"][0]["start"] - start: record
               for record in publication["records"] if record["kind"] == "entity"
               and record["payload"].get("type") == "symbol"
               and record["payload"].get("file") == path and len(record["evidence_refs"]) == 1}
    line_offsets = [0]
    for segment in content.splitlines(keepends=True):
        line_offsets.append(line_offsets[-1] + len(segment))
    for line in lines:
        if not 1 <= line < len(line_offsets):
            continue
        selected = {}
        line_start, line_end = line_offsets[line - 1], line_offsets[line]
        pending = [root]
        while pending:
            node = pending.pop()
            if node.end_byte <= line_start or node.start_byte >= line_end:
                continue
            if node.type in FUNCTIONS:
                name = node.child_by_field_name("name")
                if name is None and node.parent is not None and node.parent.type == "variable_declarator":
                    name = node.parent.child_by_field_name("name")
                if name is not None and name.start_byte in symbols:
                    selected[symbols[name.start_byte]["record_id"]] = symbols[name.start_byte]
            pending.extend(node.children)
        by_line[line] = [selected[key] for key in sorted(selected)]
    return by_line


def _distinct_symbols(by_line: dict[int, list[dict]]) -> list[dict]:
    selected = {record["record_id"]: record for records in by_line.values() for record in records}
    return [selected[key] for key in sorted(selected)]


def resolve_diff_changes(diff: str, base: dict, head: dict) -> list[dict]:
    """Resolve edits on the exact versions used to build each publication."""
    resolved = []
    for change in parse_diff(diff):
        old_file = _indexed_file(base, change["old_path"])
        new_file = _indexed_file(head, change["new_path"])
        for source, fragments in ((old_file, change["old_fragments"]),
                                  (new_file, change["new_fragments"])):
            if source is None:
                continue
            lines = source.decode("utf-8").splitlines()
            if any(1 <= line <= len(lines) and lines[line - 1] != value
                   for line, value in fragments.items()):
                raise ValueError("Diff does not match indexed revision")
        previous_by_line = _symbols_by_line(base, change["old_path"], change["old_lines"])
        current_by_line = _symbols_by_line(head, change["new_path"], change["new_lines"])
        previous = _distinct_symbols(previous_by_line)
        current = _distinct_symbols(current_by_line)
        if change["unsupported"]:
            status, reason = "unresolved", change["unsupported"]
        elif change["old_path"] != change["new_path"]:
            old_names = {record["payload"].get("name") for record in previous}
            new_names = {record["payload"].get("name") for record in current}
            if previous and len(previous) == len(current) == len(old_names) == len(new_names) and old_names == new_names:
                status, reason = "renamed", "matched_indexed_symbols"
            else:
                status, reason = "unresolved", "unsupported_rename"
        elif old_file is None and new_file is None:
            status, reason = "unresolved", "unindexed_file"
        elif new_file is None and old_file is not None and change["old_lines"]:
            status, reason = "deleted", "historical_dependents_only"
        elif old_file is None or new_file is None:
            status, reason = "unresolved", "missing_indexed_file_revision"
        else:
            status, reason = "mapped", "indexed_symbol"
        groups = [(previous_by_line, current_by_line, status, reason)]
        if status in {"mapped", "renamed", "deleted"}:
            groups = []
            for count, group_status, group_reason in (
                (1, status, reason),
                (2, "ambiguous", "multiple_enclosing_symbols"),
                (0, "unresolved", "unindexed_region"),
            ):
                old_group = {line: records for line, records in previous_by_line.items()
                             if min(len(records), 2) == count}
                new_group = {line: records for line, records in current_by_line.items()
                             if min(len(records), 2) == count}
                if old_group or new_group:
                    groups.append((old_group, new_group, group_status, group_reason))
        for old_group, new_group, status, reason in groups:
            resolved.append({"old_path": change["old_path"], "new_path": change["new_path"],
                             "base_symbols": _distinct_symbols(old_group),
                             "head_symbols": _distinct_symbols(new_group),
                             "base_lines": sorted(old_group), "head_lines": sorted(new_group),
                             "status": status, "reason": reason})
    return resolved


def _is_test(path: str) -> bool:
    filename = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or "/tests/" in path or filename.startswith("test_") or filename.endswith((".test.ts", ".test.js", ".spec.ts", ".spec.js"))


def _symbol_identity(record: dict) -> tuple:
    """Compare a source-scoped SCIP symbol without its package version."""
    payload = record["payload"]
    native = record["native_ref"]
    moniker = payload.get("symbol", "").split(" ", 4)
    symbol = tuple(moniker[:3] + moniker[4:]) if len(moniker) == 5 else (record["record_id"],)
    return (native["tenant_id"], native["product_id"], native["source_id"],
            payload["file"], payload.get("name"), symbol)


def recommend_impact(
    changes: list[dict], base: dict, head: dict, *, max_depth: int = 3, max_nodes: int = 200
) -> dict:
    """Follow only recorded local call edges; never promote guessed filenames to edges."""
    if (type(max_depth) is not int or not 0 <= max_depth <= 8
            or type(max_nodes) is not int or not 1 <= max_nodes <= 200):
        raise ValueError("Invalid Product impact traversal bounds")
    affected = {}
    candidates = {}
    components = {}
    changed_entities = {}
    truncated = bool(base.get("source_window_truncated") or head.get("source_window_truncated"))
    traversals = []
    historical_changes = []
    for change in changes:
        if change["status"] not in {"mapped", "renamed", "deleted"}:
            continue
        if change["head_symbols"]:
            traversals.append((change, head, change["head_symbols"]))
        head_symbols = {_symbol_identity(record) for record in change["head_symbols"]}
        historical_symbols = [record for record in change["base_symbols"]
                              if _symbol_identity(record) not in head_symbols and change["status"] != "renamed"]
        if historical_symbols:
            traversals.append((change, base, historical_symbols))
            if change["status"] != "deleted":
                historical_ids = {record["record_id"] for record in historical_symbols}
                by_line = _symbols_by_line(base, change["old_path"], set(change["base_lines"]))
                historical_changes.append({
                    **change, "status": "deleted", "reason": "historical_dependents_only",
                    "base_lines": sorted(line for line, records in by_line.items()
                                         if any(record["record_id"] in historical_ids for record in records)),
                    "head_lines": [],
                })
    for change, publication, symbols in traversals:
        revision = publication["source_revision"]
        entities = {record["record_id"]: record for record in publication["records"]
                    if record["kind"] == "entity" and record["payload"].get("type") == "symbol"}
        edges = sorted((record for record in publication["records"] if record["kind"] == "edge"
                        and record["relation_type"] == "calls"
                        and record["from_id"] in entities and record["to_id"] in entities),
                       key=lambda record: record["record_id"])
        roots = sorted({record["record_id"] for record in symbols})
        for record_id in roots:
            entity = entities[record_id]
            file_path = entity["payload"]["file"]
            changed_entities[(revision, record_id)] = {
                "record_id": record_id, "native_ref": entity["native_ref"],
                "file": file_path, "name": entity["payload"].get("name"),
                "source_revision": revision, "evidence_refs": entity["evidence_refs"]}
            components[(revision, file_path)] = {
                "file": file_path, "source_revision": revision,
                "source_id": entity["native_ref"]["source_id"]}
        seen = set(roots)
        frontier = set(roots)
        for depth in range(1, max_depth + 2):
            linked = {edge["from_id"]: edge for edge in edges if edge["to_id"] in frontier
                      and edge["from_id"] not in seen}
            if not linked:
                break
            if depth > max_depth:
                truncated = True
                break
            following = sorted(linked)[:max(0, max_nodes - len(affected))]
            if len(following) < len(linked):
                truncated = True
            for record_id in following:
                entity = entities[record_id]
                edge = linked[record_id]
                item = {"record_id": record_id, "native_ref": entity["native_ref"],
                        "file": entity["payload"]["file"], "name": entity["payload"].get("name"),
                        "source_revision": revision, "distance": depth, "reason": "calls",
                        "edge_id": edge["record_id"], "edge_evidence_refs": edge["evidence_refs"],
                        "evidence_refs": entity["evidence_refs"]}
                affected[(revision, record_id)] = item
                components[(revision, item["file"])] = {
                    "file": item["file"], "source_revision": revision,
                    "source_id": item["native_ref"]["source_id"]}
                if _is_test(item["file"]):
                    candidates[(revision, record_id, "direct_call")] = {
                        **item, "reason": "direct_call", "advisory": True}
            seen.update(following)
            frontier = set(following)
            if not frontier:
                break
        changed_files = {change["new_path"], change["old_path"]}
        for record in sorted(publication["records"], key=lambda record: record["record_id"]):
            if record["kind"] != "entity" or record["payload"].get("type") != "file":
                continue
            path = record["payload"]["file"]
            if not _is_test(path) or path in changed_files:
                continue
            stem = change["new_path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
            filename = path.rsplit("/", 1)[-1]
            if filename not in {f"test_{stem}.py", f"{stem}.test.ts", f"{stem}.test.js",
                                f"{stem}.spec.ts", f"{stem}.spec.js"}:
                continue
            candidates.setdefault((revision, record["record_id"], "filename_heuristic"), {
                "record_id": record["record_id"], "native_ref": record["native_ref"],
                "file": path, "source_revision": revision, "reason": "filename_heuristic",
                "evidence_refs": record["evidence_refs"], "advisory": True})
    change_details = [{"old_path": change["old_path"], "new_path": change["new_path"],
                       "base_lines": change["base_lines"], "head_lines": change["head_lines"],
                       "base_revision": base["source_revision"], "head_revision": head["source_revision"],
                       "status": change["status"], "reason": change["reason"]}
                      for change in changes + historical_changes]
    omissions = [item for item in change_details if item["status"] in {"unresolved", "ambiguous", "deleted"}]
    if base.get("excluded_cross_source") or head.get("excluded_cross_source"):
        omissions.append({"status": "unresolved", "reason": "excluded_cross_source_records",
                          "base_revision": base["source_revision"], "head_revision": head["source_revision"]})
    return {"base_revision": base["source_revision"], "head_revision": head["source_revision"],
            "changes": change_details[:max_nodes], "omissions": omissions[:max_nodes],
            "changed_entities": sorted(changed_entities.values(), key=lambda item: (item["record_id"], item["source_revision"]))[:max_nodes],
            "affected": sorted(affected.values(), key=lambda item: item["record_id"])[:max_nodes],
            "components": sorted(components.values(), key=lambda item: (item["source_id"], item["file"]))[:max_nodes],
            "candidate_tests": sorted(candidates.values(), key=lambda item: (item["record_id"], item["reason"]))[:max_nodes],
            "coverage": {"dynamic_calls": "unknown", "test_coverage": "incomplete",
                         "unresolved_changes": len(omissions)},
            "truncated": truncated or any(len(group) > max_nodes for group in
                                            (changed_entities, affected, components, candidates,
                                             change_details, omissions))}
