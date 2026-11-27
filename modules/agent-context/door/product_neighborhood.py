"""Bounded SQL neighborhoods for publications too large for the inline reader."""

FIELDS = (
    "record_id",
    "kind",
    "native_ref",
    "payload",
    "evidence_refs",
    "origin",
    "coverage",
    "from_id",
    "to_id",
    "relation_type",
)
COLUMNS = ", ".join(FIELDS)


def neighborhood(cursor, publication, target, *, max_nodes=200, max_depth=3):
    def read(sql, args):
        cursor.execute(sql, args)
        columns = [column.name for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    if isinstance(target, list):
        roots = read(
            f"""SELECT {COLUMNS} FROM understanding_records
            WHERE publication_id=%s::uuid AND kind='entity' AND payload->>'type' IN ('file','symbol')
              AND payload->>'file'=ANY(%s)
            ORDER BY (payload->>'type'='file') DESC, record_id LIMIT %s""",
            (publication["id"], target, max_nodes + 1),
        )
    else:
        path, separator, name = target.partition("::")
        roots = read(
            f"""SELECT {COLUMNS} FROM understanding_records
            WHERE publication_id=%s::uuid AND kind='entity' AND payload->>'type' IN ('file','symbol')
              AND (record_id=%s OR payload->>'symbol'=%s OR payload->>'file'=%s
                OR (payload->>'name'=%s AND (%s='' OR payload->>'file'=%s)))
            ORDER BY (payload->>'type'='file') DESC, record_id LIMIT %s""",
            (
                publication["id"],
                target,
                target,
                target,
                name if separator else target,
                separator,
                path,
                max_nodes + 1,
            ),
        )
    truncated = len(roots) > max_nodes
    selected = {row["record_id"]: row for row in roots[:max_nodes]}
    frontier = set(selected)
    edges = {}
    for depth in range(max_depth + 1):
        if not frontier:
            break
        adjacent = read(
            f"""SELECT {COLUMNS} FROM understanding_records
            WHERE publication_id=%s::uuid AND kind='edge' AND relation_type='calls'
              AND (from_id=ANY(%s) OR to_id=ANY(%s)) ORDER BY record_id LIMIT 2049""",
            (publication["id"], sorted(frontier), sorted(frontier)),
        )
        truncated |= len(adjacent) > 2048
        adjacent = adjacent[:2048]
        wanted = sorted(
            {row[key] for row in adjacent for key in ("from_id", "to_id")} - selected.keys()
        )
        for row in adjacent:
            if row["from_id"] in selected and row["to_id"] in selected:
                if len(edges) < 2048:
                    edges[row["record_id"]] = row
                else:
                    truncated = True
        if depth == max_depth:
            truncated |= bool(wanted)
            break
        free = max_nodes - len(selected)
        truncated |= len(wanted) > free
        wanted = wanted[:free]
        found = (
            read(
                f"""SELECT {COLUMNS} FROM understanding_records
            WHERE publication_id=%s::uuid AND kind='entity' AND record_id=ANY(%s) ORDER BY record_id""",
                (publication["id"], wanted),
            )
            if wanted
            else []
        )
        selected.update({row["record_id"]: row for row in found})
        for row in adjacent:
            if row["from_id"] in selected and row["to_id"] in selected:
                if len(edges) < 2048:
                    edges[row["record_id"]] = row
                else:
                    truncated = True
        frontier = {row["record_id"] for row in found}
    files = sorted(
        {row["payload"].get("file") for row in selected.values() if row["payload"].get("file")}
    )
    imports = (
        read(
            f"""SELECT {COLUMNS} FROM understanding_records
        WHERE publication_id=%s::uuid AND kind='entity' AND payload->>'type'='import'
          AND payload->>'file'=ANY(%s) ORDER BY record_id LIMIT %s""",
            (publication["id"], files, max_nodes + 1),
        )
        if files
        else []
    )
    truncated |= len(imports) > max_nodes
    header = {key: value for key, value in publication.items() if key not in FIELDS}
    return [
        {**header, **row} for row in [*selected.values(), *edges.values(), *imports[:max_nodes]]
    ], truncated
