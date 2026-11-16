"""Bounded read model for already-authorized Product structural publications."""

from collections import deque

_MAX_PATHS = 200


def trace_product_records(publications: list[dict], target: str, *, destination: str | None = None,
                          max_depth: int = 3, max_nodes: int = 200) -> dict:
    """Walk at most 200 directed paths; callers must authorize every publication first."""
    if (not isinstance(target, str) or not 0 < len(target) <= 512
            or (destination is not None and (not isinstance(destination, str) or not 0 < len(destination) <= 512))
            or type(max_depth) is not int or not 0 <= max_depth <= 8
            or type(max_nodes) is not int or not 1 <= max_nodes <= 200):
        raise ValueError("Invalid Product trace target or traversal bounds")
    entities = {}
    edges = []
    conflicting = set()
    for publication in publications:
        for record in publication["records"]:
            native = record.get("native_ref")
            record_id = record.get("record_id")
            if (not isinstance(native, dict) or not isinstance(record_id, str)
                    or not all(isinstance(native.get(key), str) and native[key]
                               for key in ("tenant_id", "product_id", "source_id", "native_revision"))
                    or not record_id.startswith(
                        f"{native['tenant_id']}:{native['product_id']}:{native['source_id']}:")
                    or native["native_revision"] != publication["source_revision"]):
                continue
            entry = {**record, "publication_id": publication["publication_id"],
                     "source_revision": publication["source_revision"]}
            if record["kind"] == "entity":
                if record_id in entities:
                    conflicting.add(record_id)
                else:
                    entities[record_id] = entry
            elif record["kind"] == "edge":
                edges.append(entry)
    for record_id in conflicting:
        entities.pop(record_id)
    result = {"target": target, "status": "not_found", "paths": [], "gaps": [],
              "coverage": {"dynamic_calls": "unknown", "max_depth": max_depth, "max_nodes": max_nodes,
                           "max_paths": _MAX_PATHS, "entities_visited": 0, "cycles_skipped": 0},
              "truncated": False}
    if target not in entities:
        return result
    scope = entities[target]["native_ref"]
    entities = {record_id: entity for record_id, entity in entities.items()
                if all(entity["native_ref"][key] == scope[key] for key in ("tenant_id", "product_id"))}
    adjacency = {record_id: [] for record_id in entities}
    missing_transitions = set()
    for edge in edges:
        if (edge["from_id"] in entities
                and all(edge["native_ref"][key] == scope[key] for key in ("tenant_id", "product_id"))):
            if edge["to_id"] in entities:
                adjacency[edge["from_id"]].append(edge)
            else:
                missing_transitions.add(edge["from_id"])
    for outgoing in adjacency.values():
        outgoing.sort(key=lambda edge: (edge["to_id"], edge["record_id"]))
    queue = deque([(target, [target], [])])
    visited = {target}
    gap_ids = set()
    while queue:
        current, node_ids, path_edges = queue.popleft()
        if destination is not None and current == destination:
            result["paths"].append({"entities": [entities[record_id] for record_id in node_ids],
                                    "relationships": path_edges})
            continue
        if current in missing_transitions:
            gap_ids.add(current)
        outgoing = adjacency[current]
        if not outgoing or len(path_edges) == max_depth:
            result["paths"].append({"entities": [entities[record_id] for record_id in node_ids],
                                    "relationships": path_edges})
            if len(path_edges) == max_depth and any(edge["to_id"] not in node_ids for edge in outgoing):
                result["truncated"] = True
            continue
        extended = False
        for edge in outgoing:
            next_id = edge["to_id"]
            if next_id in node_ids:
                result["coverage"]["cycles_skipped"] += 1
                continue
            if ((next_id not in visited and len(visited) >= max_nodes)
                    or len(queue) + len(result["paths"]) >= _MAX_PATHS):
                result["truncated"] = True
                continue
            visited.add(next_id)
            extended = True
            queue.append((next_id, [*node_ids, next_id], [*path_edges, edge]))
        if not extended:
            result["paths"].append({"entities": [entities[record_id] for record_id in node_ids],
                                    "relationships": path_edges})
    result["coverage"]["entities_visited"] = len(visited)
    result["paths"].sort(key=lambda path: tuple(entity["record_id"] for entity in path["entities"]))
    if destination is not None and destination not in visited:
        gap_ids.update(path["entities"][-1]["record_id"] for path in result["paths"])
    result["gaps"] = [{"after_id": record_id, "reason": "missing_transition"} for record_id in sorted(gap_ids)]
    result["status"] = "ok" if result["paths"] and not gap_ids else "partial"
    return result
