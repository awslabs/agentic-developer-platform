"""Bounded outgoing relationships within already-selected current publications."""

from sqlalchemy import text

LIMIT = 2048


async def bounded_trace_rows(db, query, scope, target, *, max_nodes, max_depth):
    async def read(predicate, values, limit):
        result = await db.execute(
            text(query + " AND (" + predicate + ") ORDER BY p.asset_id, r.record_id LIMIT :window_limit FOR SHARE OF p, asset"),
            {**scope, **values, "window_limit": limit},
        )
        return list(result.mappings())

    roots = await read("r.kind='entity' AND r.record_id=:target", {"target": target}, 2)
    if len(roots) != 1:
        return [], len(roots) > 1
    selected = {roots[0]["record_id"]: roots[0]}
    frontier = set(selected)
    edges = {}
    truncated = False
    for depth in range(max_depth + 1):
        if not frontier:
            break
        found = await read("r.kind='edge' AND r.from_id=ANY(CAST(:frontier AS text[]))", {"frontier": sorted(frontier)}, LIMIT + 1)
        truncated |= len(found) > LIMIT
        candidates = found[:LIMIT]
        wanted = sorted({row["to_id"] for row in candidates} - selected.keys())
        if depth == max_depth:
            truncated |= bool(wanted)
            for row in candidates:
                if row["to_id"] in selected:
                    if len(edges) + len(selected) >= LIMIT:
                        truncated = True
                        break
                    edges[row["record_id"]] = row
            break
        free = min(max_nodes - len(selected), LIMIT - len(selected) - len(edges))
        truncated |= len(wanted) > free
        next_rows = (
            await read("r.kind='entity' AND r.record_id=ANY(CAST(:wanted AS text[]))", {"wanted": wanted[:free]}, free + 1) if free and wanted else []
        )
        selected.update({row["record_id"]: row for row in next_rows[:free]})
        for row in candidates:
            if len(edges) + len(selected) >= LIMIT:
                truncated = True
                break
            edges[row["record_id"]] = row
        frontier = {row["record_id"] for row in next_rows[:free]}
    return [*selected.values(), *edges.values()], truncated
