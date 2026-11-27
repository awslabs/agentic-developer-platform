"""Convert isolated SCIP output to versioned, Product-qualified understanding records."""

from __future__ import annotations

import hashlib
from pathlib import Path

from scip_ingester import is_local_symbol, parse_moniker_kind, parse_moniker_name
from scip_proto.scip_pb2 import ROLE_DEFINITION
from tree_sitter import Language, Parser
import tree_sitter_python
import tree_sitter_typescript

MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
# Keep aligned with the shared inline UnderstandingAdmission contract. The
# credential-free ingestion image deliberately does not import Gateway code.
MAX_RECORDS = 2048
CALLABLE_TYPES = {"function_definition", "function_declaration", "function_expression",
                  "generator_function", "generator_function_declaration", "method_definition",
                  "arrow_function", "lambda"}


def _source_paths(index):
    paths = getattr(index, "source_paths", None)
    return paths if paths is not None else (doc.relative_path for doc in index.documents)


def source_bundle(snapshot: str, indexes: list) -> tuple[bytes, dict[str, tuple[int, bytes]]]:
    """Freeze only real indexed files; positions address the exact uploaded bytes."""
    bundles, offsets = source_bundles(snapshot, indexes)
    if len(bundles) != 1:
        raise ValueError("Structural source evidence exceeds publication limit")
    return bundles[0], offsets


def source_bundles(
    snapshot: str, indexes: list
) -> tuple[list[bytes], dict[str, tuple[int, bytes]]]:
    """Split only between files so evidence spans never cross object versions."""
    root = Path(snapshot).resolve()
    contents = bytearray()
    bundles, base = [], 0
    offsets = {}
    for path in sorted(
        {path for index in indexes for path in _source_paths(index)}
    ):
        if not path or path.startswith("/") or "\\" in path or any(part in {".", "..", ""} for part in path.split("/")):
            raise ValueError("Invalid SCIP source path")
        source = root / path
        if (any((root.joinpath(*path.split("/")[:part])).is_symlink()
                for part in range(1, len(path.split("/")) + 1))
                or not source.is_file() or not source.resolve().is_relative_to(root)):
            raise ValueError("SCIP source is not an admitted regular file")
        data = source.read_bytes()
        if not data:
            continue
        if len(data) > MAX_EVIDENCE_BYTES:
            raise ValueError("One structural source file exceeds the evidence limit")
        if len(contents) + len(data) > MAX_EVIDENCE_BYTES:
            bundles.append(bytes(contents))
            base += len(contents)
            contents.clear()
        if base + len(contents) + len(data) > 128 * MAX_EVIDENCE_BYTES:
            raise ValueError("Structural evidence exceeds the publication limit")
        offsets[path] = (base + len(contents), data)
        contents.extend(data)
    if not contents:
        raise ValueError("No indexed source evidence")
    bundles.append(bytes(contents))
    return bundles, offsets


def structure_records(
    indexes: list,
    offsets: dict[str, tuple[int, bytes]],
    *,
    tenant_id: str,
    product_id: str,
    asset_id: str,
    source_revision: str,
    artifact: dict | list,
    max_records=MAX_RECORDS,
) -> list[dict]:
    """Emit files, local definitions, imports and only statically known local calls."""
    qualified = f"{tenant_id}:{product_id}:{asset_id}:"
    records: list[dict] = []
    definitions: dict[tuple[str, str], set[str]] = {}
    callables: set[str] = set()
    definition_spans: dict[str, dict[tuple[int, int], str]] = {path: {} for path in offsets}
    by_id: dict[str, dict] = {}
    file_ids = {path: qualified + "file:" + hashlib.sha256(path.encode()).hexdigest()
                for path in offsets}

    def symbol_key(path, symbol):
        return (path if is_local_symbol(symbol) else "", symbol)

    def record(
        record_id, kind, path, start, end, payload, *, from_id=None, to_id=None, relation_type=None
    ):
        base, data = offsets[path]
        if not 0 <= start < end <= len(data):
            return
        if isinstance(artifact, list):
            matches = [
                (ref, origin)
                for ref, origin, limit in artifact
                if origin <= base + start < base + end <= limit
            ]
            if len(matches) != 1:
                raise ValueError("Structural evidence does not belong to one admitted object")
            reference, origin = matches[0]
            evidence = {**reference, "start": base + start - origin, "end": base + end - origin}
        else:
            evidence = {**artifact, "start": base + start, "end": base + end}
        if record_id in by_id:
            if evidence not in by_id[record_id]["evidence_refs"]:
                by_id[record_id]["evidence_refs"].append(evidence)
            return
        item = {
            "record_id": record_id, "kind": kind, "record_revision": 1,
            "native_ref": {"tenant_id": tenant_id, "product_id": product_id,
                           "source_id": asset_id, "native_id": record_id,
                           "native_revision": source_revision},
            "payload": {**payload, "file": path, "source_revision": source_revision},
            "evidence_refs": [evidence],
            "origin": "extracted", "coverage": {"dynamic_calls": "unknown"},
            "from_id": from_id, "to_id": to_id, "relation_type": relation_type,
        }
        by_id[record_id] = item
        records.append(item)
        if len(records) > max_records:
            raise ValueError("Structural record count exceeds publication limit")

    for path, (_, data) in offsets.items():
        record(file_ids[path], "entity", path, 0, len(data), {"type": "file"})

    for index in indexes:
        for document in index.documents:
            path = document.relative_path
            if path not in offsets:
                continue
            data = offsets[path][1]
            syntax = _syntax_tree(path, data)
            source_positions = _source_positions(data)
            for occurrence in document.occurrences:
                if not occurrence.symbol_roles & ROLE_DEFINITION or not occurrence.symbol:
                    continue
                span = _occurrence_span(offsets[path][1], occurrence.range, source_positions)
                if span is None or _is_import(syntax, span):
                    continue
                symbol = occurrence.symbol
                callable_definition = _defines_callable(syntax, span)
                if is_local_symbol(symbol) and not callable_definition:
                    continue
                symbol_id = qualified + "symbol:" + hashlib.sha256((path + "\0" + symbol).encode()).hexdigest()
                definitions.setdefault(symbol_key(path, symbol), set()).add(symbol_id)
                definition_spans[path][span] = symbol_id
                if callable_definition:
                    callables.add(symbol_id)
                record(symbol_id, "entity", path, *span,
                       {"type": "symbol", "symbol": symbol,
                        "name": offsets[path][1][span[0]:span[1]].decode() if is_local_symbol(symbol) else parse_moniker_name(symbol),
                        "kind": "function" if callable_definition else parse_moniker_kind(symbol),
                        "line": occurrence.range[0] + 1})

    for index in indexes:
        for document in index.documents:
            path = document.relative_path
            if path not in offsets:
                continue
            data = offsets[path][1]
            syntax = _syntax_tree(path, data)
            source_positions = _source_positions(data)
            for occurrence in document.occurrences:
                if not occurrence.symbol:
                    continue
                span = _occurrence_span(offsets[path][1], occurrence.range, source_positions)
                if span is None:
                    continue
                if _is_import(syntax, span):
                    identity = f"{path}\0{span[0]}\0{occurrence.symbol}"
                    record(qualified + "import:" + hashlib.sha256(identity.encode()).hexdigest(),
                           "entity", path, *span,
                           {"type": "import", "symbol": occurrence.symbol, "name": parse_moniker_name(occurrence.symbol),
                            "resolved": symbol_key(path, occurrence.symbol) in definitions})
                    continue
                if occurrence.symbol_roles & ROLE_DEFINITION:
                    continue
                callees = definitions.get(symbol_key(path, occurrence.symbol), set())
                if len(callees) != 1 or not callees <= callables:
                    continue
                caller = definition_spans[path].get(_call_owner(syntax, span))
                if caller is None:
                    continue
                callee = next(iter(callees))
                identity = f"{path}\0{span[0]}\0{caller}\0{callee}"
                record(qualified + "call:" + hashlib.sha256(identity.encode()).hexdigest(),
                       "edge", path, *span, {"type": "call", "line": occurrence.range[0] + 1},
                       from_id=caller, to_id=callee, relation_type="calls")
    return records


def _syntax_tree(path: str, data: bytes):
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        language = tree_sitter_python.language()
    elif suffix in {".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"}:
        language = tree_sitter_typescript.language_typescript()
    elif suffix in {".tsx", ".jsx"}:
        language = tree_sitter_typescript.language_tsx()
    else:
        return None
    root = Parser(Language(language)).parse(data).root_node
    return None if root.has_error else root


def _is_import(root, span: tuple[int, int]) -> bool:
    node = root.descendant_for_byte_range(*span) if root is not None else None
    while node is not None:
        if node.type in {"import_statement", "import_from_statement"}:
            return True
        node = node.parent
    return False


def _call_owner(root, span: tuple[int, int]) -> tuple[int, int] | None:
    """Resolve a call's lexical owner, never a preceding or anonymous definition."""
    if root is None:
        return None
    target = root.descendant_for_byte_range(*span)
    if (target.start_byte, target.end_byte) != span or target.type not in {"identifier", "property_identifier"}:
        return None
    while target.parent is not None:
        parent = target.parent
        if (parent.type == "parenthesized_expression" and parent.named_children == [target]
                or parent.type == "attribute" and parent.child_by_field_name("attribute") == target
                or parent.type == "member_expression" and parent.child_by_field_name("property") == target):
            target = parent
        else:
            break
    call = target.parent
    if call is None or call.type not in {"call", "call_expression"} or call.child_by_field_name("function") != target:
        return None
    owner = call.parent
    while owner is not None:
        if owner.type in CALLABLE_TYPES:
            body = owner.child_by_field_name("body")
            if body is None or not body.start_byte <= call.start_byte < call.end_byte <= body.end_byte:
                return None
            name = _callable_name(owner)
            return (name.start_byte, name.end_byte) if name is not None else None
        owner = owner.parent
    return None


def _callable_name(node):
    name = node.child_by_field_name("name")
    if name is None and node.parent is not None and node.parent.type == "variable_declarator":
        name = node.parent.child_by_field_name("name")
    return name


def _defines_callable(root, span: tuple[int, int]) -> bool:
    if root is None:
        return False
    name = root.descendant_for_byte_range(*span)
    if (name.start_byte, name.end_byte) != span or name.parent is None:
        return False
    owner = name.parent
    if owner.type == "variable_declarator":
        owner = owner.child_by_field_name("value")
    return owner is not None and owner.type in CALLABLE_TYPES and _callable_name(owner) == name


def _source_positions(data):
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeError:
        return None
    offsets, position = [], 0
    for line in lines:
        offsets.append(position)
        position += len(line.encode("utf-8")) + 1
    return lines, offsets


def _occurrence_span(data: bytes, coordinates, source_positions=None) -> tuple[int, int] | None:
    """Convert scip-python 0.6.6 / scip-typescript 0.4.0 UTF-16 columns to bytes."""
    positions = list(coordinates)
    if len(positions) == 3:
        start_line, start_column, end_column = positions
        end_line = start_line
    elif len(positions) == 4:
        start_line, start_column, end_line, end_column = positions
    else:
        return None
    source_positions = source_positions or _source_positions(data)
    if source_positions is None:
        return None
    lines, line_offsets = source_positions
    if not 0 <= start_line <= end_line < len(lines):
        return None
    try:
        start = line_offsets[start_line] + _column_bytes(lines[start_line], start_column)
        end = line_offsets[end_line] + _column_bytes(lines[end_line], end_column)
    except (UnicodeError, ValueError):
        return None
    return (start, end) if 0 <= start < end <= len(data) else None


def _column_bytes(line: str, column: int) -> int:
    encoded = line.encode("utf-16-le")
    if not 0 <= column * 2 <= len(encoded):
        raise ValueError("SCIP column outside source line")
    return len(encoded[:column * 2].decode("utf-16-le").encode("utf-8"))
