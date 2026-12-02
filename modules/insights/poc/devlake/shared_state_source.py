"""Compare shared data, program definitions, sequences and authorization across cleanup."""

import hashlib
import json
import re

import collection_result_source
import workload_cleanup

KEY = "shared_state"
STAGE = "shared-state-before-cleanup"
RELATION = re.compile(r"[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
MAX_ROWS = 100000
MAX_AUTH_ROWS = 10000
MAX_DEFINITION_ROWS = 10000
MAX_SEQUENCES = 10000
MAX_CATALOG_ROWS = 10000
MAX_PROGRAM_ROWS = 10000


def digest(value):
    return hashlib.sha256(workload_cleanup._bytes(value)).hexdigest()


def selection(config):
    if (not isinstance(config, dict) or set(config) != {"database", "relations"} or
            not isinstance(config["database"], dict) or not isinstance(config["relations"], list) or
            not 1 <= len(config["relations"]) <= 64 or
            any(not isinstance(name, str) or not RELATION.fullmatch(name) for name in config["relations"]) or
            config["relations"] != sorted(set(config["relations"]))):
        raise ValueError("shared state requires an exact bounded table selection")
    fields = {"host", "database", "cell", "resource_id", "username", "writer_username", "ca_path",
              "region", "account", "role", "worker_role", "label"}
    if (set(config["database"]) != fields or
            any(not isinstance(value, str) or not value for value in config["database"].values())):
        raise ValueError("shared state requires the selected independent IAM database reader")
    return digest(config)


def acl_query(column, kind=None, owner=None):
    entries = f"COALESCE({column}, acldefault('{kind}', {owner}))" if kind else column
    return f"""(SELECT COALESCE(jsonb_agg(entry::text ORDER BY entry::text COLLATE "C"), '[]'::jsonb)
                FROM unnest({entries}) entry)"""


def authorization_query(config):
    relations = ", ".join(f"'{name}'::regclass" for name in config["relations"])
    return f"""WITH selected_relations AS (
        SELECT * FROM pg_class WHERE oid IN ({relations})
    ), bounded_roles AS (
        SELECT oid, rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
               rolreplication, rolconnlimit, rolvaliduntil, rolbypassrls,
               ARRAY(SELECT setting FROM unnest(rolconfig) setting ORDER BY setting COLLATE "C") AS settings
        FROM pg_roles ORDER BY oid LIMIT {MAX_AUTH_ROWS + 1}
    ), bounded_memberships AS (
        SELECT * FROM pg_auth_members ORDER BY roleid, member, grantor LIMIT {MAX_AUTH_ROWS + 1}
    ), bounded_policies AS (
        SELECT polrelid, polname, polcmd, polpermissive,
               ARRAY(SELECT unnest(polroles) ORDER BY 1) AS roles,
               pg_get_expr(polqual, polrelid) AS using_expression,
               pg_get_expr(polwithcheck, polrelid) AS check_expression
        FROM pg_policy WHERE polrelid IN (SELECT oid FROM selected_relations)
        ORDER BY polrelid, polname COLLATE "C" LIMIT {MAX_AUTH_ROWS + 1}
    )
    SELECT jsonb_build_object('schema_version', 'shared-authorization/1',
        'role_count', (SELECT count(*) FROM bounded_roles),
        'membership_count', (SELECT count(*) FROM bounded_memberships),
        'policy_count', (SELECT count(*) FROM bounded_policies),
        'sha256', encode(sha256(convert_to(jsonb_build_object(
            'database', (SELECT jsonb_build_object('owner', datdba, 'allow_connections', datallowconn,
                'connection_limit', datconnlimit, 'acl', {acl_query('datacl', 'd', 'datdba')})
                FROM pg_database WHERE datname = current_database()),
            'schemas', (SELECT jsonb_agg(jsonb_build_array(oid, nspowner,
                {acl_query('nspacl', 'n', 'nspowner')}) ORDER BY oid)
                FROM pg_namespace WHERE oid IN (SELECT relnamespace FROM selected_relations)),
            'tables', (SELECT jsonb_agg(jsonb_build_array(oid, relowner, relrowsecurity,
                relforcerowsecurity, {acl_query('relacl', 'r', 'relowner')}) ORDER BY oid)
                FROM selected_relations),
            'columns', (SELECT jsonb_agg(jsonb_build_array(attrelid, attnum,
                {acl_query('attacl')}) ORDER BY attrelid, attnum)
                FROM pg_attribute WHERE attrelid IN (SELECT oid FROM selected_relations)
                AND attnum > 0 AND NOT attisdropped),
            'roles', (SELECT jsonb_agg(to_jsonb(role) ORDER BY oid) FROM bounded_roles role),
            'memberships', (SELECT COALESCE(jsonb_agg(to_jsonb(membership) - 'oid'
                ORDER BY roleid, member, grantor), '[]'::jsonb) FROM bounded_memberships membership),
            'policies', (SELECT COALESCE(jsonb_agg(to_jsonb(policy)
                ORDER BY polrelid, polname COLLATE "C"), '[]'::jsonb) FROM bounded_policies policy)
        )::text, 'UTF8')), 'hex'))"""


def definition_query(config):
    relations = ", ".join(f"'{name}'::regclass" for name in config["relations"])
    return f"""WITH selected_relations AS (
        SELECT * FROM pg_class WHERE oid IN ({relations})
    ), definitions AS (
        SELECT 'relation' AS kind, oid AS object_oid, jsonb_build_object(
            'kind', relkind, 'persistence', relpersistence, 'access_method', relam,
            'tablespace', reltablespace, 'replica_identity', relreplident,
            'options', ARRAY(SELECT option FROM unnest(reloptions) option ORDER BY option COLLATE "C"),
            'partition_key', pg_get_partkeydef(oid), 'partition_bound', pg_get_expr(relpartbound, oid),
            'parents', (SELECT jsonb_agg(to_jsonb(parent) ORDER BY inhseqno)
                        FROM pg_inherits parent WHERE inhrelid = selected_relations.oid)
        ) AS definition FROM selected_relations
        UNION ALL
        SELECT 'constraint', oid, to_jsonb(constraint_row) || jsonb_build_object(
            'definition', pg_get_constraintdef(oid))
        FROM pg_constraint constraint_row WHERE conrelid IN (SELECT oid FROM selected_relations)
        UNION ALL
        SELECT 'index', indexrelid, jsonb_build_object(
            'definition', pg_get_indexdef(indexrelid), 'valid', indisvalid, 'ready', indisready,
            'live', indislive, 'replica_identity', indisreplident, 'clustered', indisclustered,
            'tablespace', reltablespace,
            'options', ARRAY(SELECT option FROM unnest(reloptions) option ORDER BY option COLLATE "C"))
        FROM pg_index JOIN pg_class ON oid = indexrelid
        WHERE indrelid IN (SELECT oid FROM selected_relations)
        UNION ALL
        SELECT 'trigger', oid, to_jsonb(trigger_row) || jsonb_build_object(
            'definition', pg_get_triggerdef(oid))
        FROM pg_trigger trigger_row WHERE tgrelid IN (SELECT oid FROM selected_relations)
        UNION ALL
        SELECT 'trigger_function', oid, jsonb_build_object(
            'definition', pg_get_functiondef(oid), 'owner', proowner, 'acl', {acl_query('proacl', 'f', 'proowner')})
        FROM pg_proc WHERE oid IN (
            SELECT tgfoid FROM pg_trigger WHERE tgrelid IN (SELECT oid FROM selected_relations))
        UNION ALL
        SELECT 'rule', oid, jsonb_build_object('definition', pg_get_ruledef(oid), 'enabled', ev_enabled)
        FROM pg_rewrite WHERE ev_class IN (SELECT oid FROM selected_relations)
    ), bounded AS (
        SELECT * FROM definitions ORDER BY kind COLLATE "C", object_oid LIMIT {MAX_DEFINITION_ROWS + 1}
    )
    SELECT jsonb_build_object('schema_version', 'shared-table-definitions/1',
        'entry_count', count(*), 'sha256', encode(sha256(convert_to(
            jsonb_agg(jsonb_build_array(kind, object_oid, definition)
                ORDER BY kind COLLATE "C", object_oid)::text, 'UTF8')), 'hex')) FROM bounded"""


def sequence_selection(config):
    selection(config)
    relations = ", ".join(f"'{name}'::regclass" for name in config["relations"])
    return f"""WITH selected_sequences AS (
        SELECT objid AS oid FROM pg_depend
        WHERE classid = 'pg_class'::regclass AND refclassid = 'pg_class'::regclass
            AND refobjid IN ({relations}) AND deptype IN ('a', 'i')
        UNION
        SELECT dependency.refobjid FROM pg_depend dependency
        JOIN pg_attrdef defaults ON defaults.oid = dependency.objid
        WHERE dependency.classid = 'pg_attrdef'::regclass
            AND dependency.refclassid = 'pg_class'::regclass AND defaults.adrelid IN ({relations})
    ), bounded AS (
        SELECT sequence.*, relation.relowner, relation.relacl, relation.relpersistence,
            relation.relname, relation.relnamespace, namespace.nspname,
            has_sequence_privilege(sequence.seqrelid, 'SELECT') AS readable
        FROM pg_sequence sequence JOIN pg_class relation ON relation.oid = sequence.seqrelid
        JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
        WHERE sequence.seqrelid IN (SELECT oid FROM selected_sequences)
        ORDER BY sequence.seqrelid LIMIT {MAX_SEQUENCES + 1}
    )"""


def sequence_inventory_query(config):
    return sequence_selection(config) + """
    SELECT jsonb_build_object('sequences', COALESCE(jsonb_agg(jsonb_build_object(
        'oid', seqrelid::bigint, 'schema', nspname, 'name', relname, 'readable', readable)
        ORDER BY seqrelid), '[]'::jsonb)) FROM bounded"""


def sequence_inventory(document):
    rows = document.get("sequences") if isinstance(document, dict) else None
    if (not isinstance(document, dict) or set(document) != {"sequences"} or
            not isinstance(rows, list) or len(rows) > MAX_SEQUENCES or
            any(not isinstance(row, dict) or set(row) != {"oid", "schema", "name", "readable"} or
                type(row["oid"]) is not int or not 0 < row["oid"] <= 4294967295 or
                any(not isinstance(row[field], str) or not row[field] or "\x00" in row[field] or
                    len(row[field].encode()) > 63 for field in ("schema", "name")) for row in rows) or
            [row["oid"] for row in rows] != sorted({row["oid"] for row in rows})):
        raise ValueError("shared sequence inventory is invalid or exceeds its bounded population")
    if any(row["readable"] is not True for row in rows):
        raise ValueError("shared sequences are unreadable")
    return rows


def sequence_query(config, sequences):
    sequence_inventory({"sequences": sequences})
    statements = []
    for row in sequences:
        name = ".".join('"' + row[field].replace('"', '""') + '"' for field in ("schema", "name"))
        statements.append(f"SELECT {row['oid']}::oid AS seqrelid, last_value, is_called FROM {name}")
    states = " UNION ALL ".join(statements) if statements else (
        "SELECT 0::oid AS seqrelid, 0::bigint AS last_value, false AS is_called WHERE false")
    expected = json.dumps(sequences).replace("\\", "\\\\").replace("'", "''")
    return sequence_selection(config) + f""", states AS MATERIALIZED ({states})
    SELECT jsonb_build_object('schema_version', 'shared-table-sequences/2',
        'sequence_count', count(*), 'readable_count', CASE WHEN
            (SELECT COALESCE(jsonb_agg(jsonb_build_object('oid', seqrelid::bigint, 'schema', nspname, 'name', relname, 'readable', readable)
                ORDER BY seqrelid), '[]'::jsonb) FROM bounded) = E'{expected}'::jsonb
            AND count(*) = {len(sequences)} THEN count(*) FILTER (WHERE readable) END,
        'sha256', encode(sha256(convert_to(COALESCE(jsonb_agg(
            (to_jsonb(sequence) - 'relacl') || jsonb_build_object(
                'acl', {acl_query('relacl', 'S', 'relowner')},
                'state', (SELECT jsonb_build_object('last_value', last_value, 'is_called', is_called)
                    FROM states WHERE states.seqrelid = sequence.seqrelid),
                'dependencies', (SELECT jsonb_agg(to_jsonb(dependency)
                    ORDER BY refclassid, refobjid, refobjsubid, deptype)
                    FROM pg_depend dependency WHERE classid = 'pg_class'::regclass AND objid = seqrelid))
            ORDER BY seqrelid), '[]'::jsonb)::text, 'UTF8')), 'hex')) FROM bounded sequence"""


def catalog_query(config):
    relations = ", ".join(f"'{name}'::regclass" for name in config["relations"])
    return f"""WITH schemas AS (
        SELECT oid, nspname, nspowner, {acl_query('nspacl', 'n', 'nspowner')} AS acl
        FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
        ORDER BY oid LIMIT {MAX_CATALOG_ROWS + 1}
    ), relations AS (
        SELECT relation.oid, relation.relnamespace, relation.relname, relation.relkind,
               relation.relpersistence, relation.relowner, relation.relispartition
        FROM pg_class relation JOIN schemas ON schemas.oid = relation.relnamespace
        WHERE relation.relkind IN ('r', 'p', 'f', 'm', 'v', 'S')
        ORDER BY relation.oid LIMIT {MAX_CATALOG_ROWS + 1}
    )
    SELECT jsonb_build_object('schema_version', 'shared-relation-catalog/1',
        'schema_count', (SELECT count(*) FROM schemas), 'relation_count', count(*),
        'table_count', count(*) FILTER (WHERE relkind IN ('r', 'p', 'f', 'm')),
        'selected_table_count', count(*) FILTER (WHERE oid IN ({relations}) AND relkind IN ('r', 'p')),
        'sha256', encode(sha256(convert_to(jsonb_build_object(
            'schemas', (SELECT COALESCE(jsonb_agg(to_jsonb(namespace) ORDER BY oid), '[]'::jsonb) FROM schemas namespace),
            'relations', COALESCE(jsonb_agg(to_jsonb(relation) ORDER BY oid), '[]'::jsonb)
        )::text, 'UTF8')), 'hex')) FROM relations relation"""


def program_query():
    return f"""WITH views AS MATERIALIZED (
        SELECT relation.* FROM pg_class relation JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
        WHERE relation.relkind IN ('v', 'm') AND namespace.nspname !~ '^pg_'
            AND namespace.nspname <> 'information_schema'
        ORDER BY relation.oid LIMIT {MAX_PROGRAM_ROWS + 1}
    ), routines AS MATERIALIZED (
        SELECT routine.* FROM pg_proc routine JOIN pg_namespace namespace ON namespace.oid = routine.pronamespace
        WHERE namespace.nspname !~ '^pg_' AND namespace.nspname <> 'information_schema'
        ORDER BY routine.oid LIMIT {MAX_PROGRAM_ROWS + 1}
    ), entries AS (
        SELECT 'view' AS kind, oid, 0 AS subid, jsonb_build_object(
            'oid', oid, 'namespace', relnamespace, 'name', relname, 'kind', relkind, 'owner', relowner,
            'persistence', relpersistence, 'access_method', relam, 'tablespace', reltablespace,
            'acl', {acl_query('relacl', 'r', 'relowner')},
            'options', ARRAY(SELECT option FROM unnest(reloptions) option ORDER BY option COLLATE "C")) AS value
        FROM views
        UNION ALL
        SELECT 'column', attrelid, attnum, (to_jsonb(attribute) - 'attacl') ||
            jsonb_build_object('acl', {acl_query('attacl')})
        FROM pg_attribute attribute WHERE attrelid IN (SELECT oid FROM views) AND attnum > 0 AND NOT attisdropped
        UNION ALL
        SELECT 'default', oid, 0, to_jsonb(defaults) FROM pg_attrdef defaults WHERE adrelid IN (SELECT oid FROM views)
        UNION ALL
        SELECT 'rule', oid, 0, to_jsonb(rule) FROM pg_rewrite rule WHERE ev_class IN (SELECT oid FROM views)
        UNION ALL
        SELECT 'trigger', oid, 0, to_jsonb(trigger) FROM pg_trigger trigger WHERE tgrelid IN (SELECT oid FROM views)
        UNION ALL
        SELECT 'routine', oid, 0, (to_jsonb(routine) - 'proacl' - 'proconfig') || jsonb_build_object(
            'acl', {acl_query('proacl', 'f', 'proowner')},
            'settings', ARRAY(SELECT setting FROM unnest(proconfig) setting ORDER BY setting COLLATE "C"))
        FROM routines routine
        UNION ALL
        SELECT 'aggregate', aggfnoid, 0, to_jsonb(aggregate) FROM pg_aggregate aggregate
        WHERE aggfnoid IN (SELECT oid FROM routines)
        UNION ALL
        SELECT 'language', oid, 0, (to_jsonb(language) - 'lanacl') ||
            jsonb_build_object('acl', {acl_query('lanacl', 'l', 'lanowner')}) FROM pg_language language
    ), bounded AS (
        SELECT * FROM entries ORDER BY kind COLLATE "C", oid, subid LIMIT {MAX_PROGRAM_ROWS + 1}
    )
    SELECT jsonb_build_object('schema_version', 'shared-program-definitions/1', 'entry_count', count(*),
        'sha256', encode(sha256(convert_to(COALESCE(jsonb_agg(to_jsonb(entry)
            ORDER BY kind COLLATE "C", oid, subid), '[]'::jsonb)::text, 'UTF8')), 'hex')) FROM bounded entry"""


def query(config, sequences=()):
    selection(config)
    sequences = list(sequences)
    entries = []
    for name in config["relations"]:
        schema, table = name.split(".")
        entries.append(f"""'{name}', (
            SELECT CASE WHEN relation.relkind IN ('r', 'p') THEN jsonb_build_object(
                'oid', relation.oid::bigint,
                'columns_sha256', encode(sha256(convert_to((
                    SELECT jsonb_agg(jsonb_build_array(attribute.attname,
                        format_type(attribute.atttypid, attribute.atttypmod), attribute.attnotnull,
                        attribute.attgenerated, attribute.attidentity,
                        pg_get_expr(defaults.adbin, defaults.adrelid)) ORDER BY attribute.attnum)::text
                    FROM pg_attribute attribute LEFT JOIN pg_attrdef defaults
                    ON defaults.adrelid = attribute.attrelid AND defaults.adnum = attribute.attnum
                    WHERE attribute.attrelid = relation.oid AND attribute.attnum > 0 AND NOT attribute.attisdropped
                ), 'UTF8')), 'hex'),
                'data', (SELECT jsonb_build_object('rows', count(*),
                    'sha256', encode(sha256(convert_to(COALESCE(
                        string_agg(row_hash, '' ORDER BY row_hash COLLATE "C"), ''), 'UTF8')), 'hex'))
                    FROM (SELECT encode(sha256(convert_to(to_jsonb(source_row)::text, 'UTF8')), 'hex') AS row_hash
                          FROM "{schema}"."{table}" source_row LIMIT {MAX_ROWS + 1}) bounded)
            ) ELSE NULL END FROM pg_class relation WHERE relation.oid = '{name}'::regclass
        )""")
    return """BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL row_security = off;
SET LOCAL search_path = pg_catalog;
SET LOCAL timezone = 'UTC';
SET LOCAL datestyle = 'ISO, YMD';
SET LOCAL intervalstyle = 'iso_8601';
SET LOCAL bytea_output = 'hex';
SET LOCAL extra_float_digits = 3;
SET LOCAL lock_timeout = '5s';
SELECT jsonb_build_object('database', current_database(), 'reader', current_user,
    'programs', (""" + program_query() + "), 'catalog', (" + catalog_query(config) + "), 'authorization', (" + authorization_query(config) + "), 'definitions', (" + definition_query(config) + "), 'sequences', (" + sequence_query(config, sequences) + "), 'relations', " + " || ".join(
        "jsonb_build_object(" + entry + ")" for entry in entries) + ");\nCOMMIT;\n"


def validate_state(config, state, *, require_authorization=False, require_definitions=False, require_sequences=False,
                   require_catalog=False, require_programs=False):
    selection(config)
    fields = {"database", "reader", "relations"}
    if require_authorization or isinstance(state, dict) and "authorization" in state:
        fields.add("authorization")
    if require_definitions or isinstance(state, dict) and "definitions" in state:
        fields.add("definitions")
    if require_sequences or isinstance(state, dict) and "sequences" in state:
        fields.add("sequences")
    if require_catalog or isinstance(state, dict) and "catalog" in state:
        fields.add("catalog")
    if require_programs or isinstance(state, dict) and "programs" in state:
        fields.add("programs")
    if (not isinstance(state, dict) or set(state) != fields or
            state["database"] != config["database"]["database"] or
            state["reader"] != config["database"]["username"] or
            not isinstance(state["relations"], dict) or set(state["relations"]) != set(config["relations"])):
        raise ValueError("shared state readback differs from selected database and tables")
    if "programs" in state:
        programs = state["programs"]
        if (not isinstance(programs, dict) or set(programs) != {"schema_version", "sha256", "entry_count"} or
                programs["schema_version"] != "shared-program-definitions/1" or
                not isinstance(programs["sha256"], str) or not DIGEST.fullmatch(programs["sha256"]) or
                type(programs["entry_count"]) is not int or not 0 <= programs["entry_count"] <= MAX_PROGRAM_ROWS):
            raise ValueError("shared program readback is missing or exceeds its bounded population")
    if "catalog" in state:
        catalog = state["catalog"]
        if (not isinstance(catalog, dict) or set(catalog) != {
                "schema_version", "sha256", "schema_count", "relation_count", "table_count", "selected_table_count"} or
                catalog["schema_version"] != "shared-relation-catalog/1" or
                not isinstance(catalog["sha256"], str) or not DIGEST.fullmatch(catalog["sha256"]) or
                any(type(catalog[field]) is not int or not 0 <= catalog[field] <= MAX_CATALOG_ROWS
                    for field in ("schema_count", "relation_count", "table_count", "selected_table_count")) or
                catalog["schema_count"] < 1 or catalog["selected_table_count"] != len(config["relations"]) or
                not catalog["selected_table_count"] <= catalog["table_count"] <= catalog["relation_count"]):
            raise ValueError("shared catalog readback is missing or exceeds its bounded population")
    if "authorization" in state:
        authorization = state["authorization"]
        if (not isinstance(authorization, dict) or set(authorization) != {
                "schema_version", "sha256", "role_count", "membership_count", "policy_count"} or
                authorization["schema_version"] != "shared-authorization/1" or
                not isinstance(authorization["sha256"], str) or not DIGEST.fullmatch(authorization["sha256"]) or
                any(type(authorization[key]) is not int or not 0 <= authorization[key] <= MAX_AUTH_ROWS
                    for key in ("role_count", "membership_count", "policy_count")) or
                not authorization["role_count"]):
            raise ValueError("shared authorization readback is missing or exceeds its bounded population")
    if "definitions" in state:
        definitions = state["definitions"]
        if (not isinstance(definitions, dict) or set(definitions) != {"schema_version", "sha256", "entry_count"} or
                definitions["schema_version"] != "shared-table-definitions/1" or
                not isinstance(definitions["sha256"], str) or not DIGEST.fullmatch(definitions["sha256"]) or
                type(definitions["entry_count"]) is not int or
                not len(config["relations"]) <= definitions["entry_count"] <= MAX_DEFINITION_ROWS):
            raise ValueError("shared definitions readback is missing or exceeds its bounded population")
    if "sequences" in state:
        sequences = state["sequences"]
        if (not isinstance(sequences, dict) or set(sequences) != {
                "schema_version", "sha256", "sequence_count", "readable_count"} or
                sequences["schema_version"] not in ("shared-table-sequences/1", "shared-table-sequences/2") or
                require_sequences and sequences["schema_version"] != "shared-table-sequences/2" or
                not isinstance(sequences["sha256"], str) or not DIGEST.fullmatch(sequences["sha256"]) or
                type(sequences["sequence_count"]) is not int or
                not 0 <= sequences["sequence_count"] <= MAX_SEQUENCES or
                type(sequences["readable_count"]) is not int or
                sequences["readable_count"] != sequences["sequence_count"]):
            raise ValueError("shared sequences are unreadable or exceed their bounded population")
    for table in state["relations"].values():
        if (not isinstance(table, dict) or set(table) != {"oid", "columns_sha256", "data"} or
                type(table["oid"]) is not int or table["oid"] <= 0 or
                not isinstance(table["columns_sha256"], str) or not DIGEST.fullmatch(table["columns_sha256"]) or
                not isinstance(table["data"], dict) or set(table["data"]) != {"rows", "sha256"} or
                type(table["data"]["rows"]) is not int or not 0 <= table["data"]["rows"] <= MAX_ROWS or
                not isinstance(table["data"]["sha256"], str) or not DIGEST.fullmatch(table["data"]["sha256"])):
            raise ValueError("shared state readback is missing or exceeds its bounded population")
    return state


def read_state(config):
    import subprocess
    import publish

    inventory = collection_result_source._read_query(
        config["database"], sequence_inventory_query(config), publish.broker, subprocess.run)
    sequences = sequence_inventory(inventory)
    state = collection_result_source._read_query(config["database"], query(config, sequences), publish.broker, subprocess.run)
    return validate_state(config, state, require_authorization=True, require_definitions=True, require_sequences=True,
                          require_catalog=True, require_programs=True)


def identity(config, store, record):
    import operating_batch_source

    binding = record.get("campaign")
    request = record.get("finalization_requested")
    if (not isinstance(binding, dict) or not isinstance(request, dict) or
            binding.get("campaign_id") != config.get("campaign_id") or
            binding.get("source_revision") != config.get("source_revision")):
        raise ValueError("shared state observation requires the sealed terminal campaign")
    campaign_id, revision = binding["campaign_id"], binding["source_revision"]
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    return {"campaign": binding, "request_sha256": digest({key: request[key] for key in ("at", "reason")}),
            "initial_sha256": store.verify_chain(campaign_id, revision, -1),
            "selection_sha256": selection(config[KEY])}


def validate_baseline(config, baseline, expected):
    if (not isinstance(baseline, dict) or set(baseline) != {"identity", "status", "state"} or
            baseline["identity"] != expected or baseline["status"] not in ("observed", "unavailable") or
            (baseline["status"] == "unavailable" and baseline["state"] is not None)):
        raise ValueError("shared state baseline differs from the sealed cleanup")
    if baseline["status"] == "observed":
        validate_state(config[KEY], baseline["state"])


def before_cleanup(config, store, record, read=None):
    if KEY not in config:
        return
    expected = identity(config, store, record)
    campaign_id, revision = config["campaign_id"], config["source_revision"]
    baseline = workload_cleanup._read(store, campaign_id, revision, STAGE)
    if baseline is not None:
        validate_baseline(config, baseline, expected)
        return digest(baseline)
    started = workload_cleanup._read(store, campaign_id, revision, STAGE + "-started")
    state = None
    if started is None:
        workload_cleanup._save(store, campaign_id, revision, STAGE + "-started", expected)
        if not record.get("finalization_complete") and not record.get("optional_cleanup") and not any(
                artifact.get("cleanup") or artifact.get("receipt") for artifact in record["artifacts"].values()):
            try:
                state = validate_state(config[KEY], (read or read_state)(config[KEY]),
                                       require_authorization=True, require_definitions=True, require_sequences=True,
                                       require_catalog=True, require_programs=True)
            except (ValueError, OSError):
                state = None
    elif started != expected:
        raise ValueError("shared state observation was started for a different cleanup")
    baseline = {"identity": expected, "status": "observed" if state is not None else "unavailable", "state": state}
    workload_cleanup._save(store, campaign_id, revision, STAGE, baseline)
    return digest(baseline)


def observe(config, store, record, read=None):
    expected = identity(config, store, record)
    if not record.get("finalization_complete"):
        raise ValueError("shared state readback requires completed cleanup")
    baseline = workload_cleanup._read(store, config["campaign_id"], config["source_revision"], STAGE)
    result = {"scope": "selected-shared-table-data", "selection_sha256": expected["selection_sha256"],
              "baseline_sha256": digest(baseline), "status": "unavailable", "authorization_status": "unavailable",
              "definitions_status": "unavailable", "sequences_status": "unavailable", "catalog_status": "unavailable",
              "table_coverage": "unavailable", "programs_status": "unavailable"}
    if (baseline is not None or record.get("shared_state_baseline_sha256")) and (
            record.get("shared_state_baseline_sha256") != digest(baseline)):
        raise ValueError("shared state baseline differs from protected ledger readback")
    if baseline is None:
        return result
    validate_baseline(config, baseline, expected)
    if baseline["status"] == "unavailable":
        return result
    try:
        observed = validate_state(config[KEY], (read or read_state)(config[KEY]),
                                  require_authorization=True, require_definitions=True, require_sequences=True,
                                  require_catalog=True, require_programs=True)
    except (ValueError, OSError):
        return result
    if "authorization" in baseline["state"]:
        result["authorization_status"] = (
            "unchanged" if observed["authorization"] == baseline["state"]["authorization"] else "changed")
    if "definitions" in baseline["state"]:
        result["definitions_status"] = (
            "unchanged" if observed["definitions"] == baseline["state"]["definitions"] else "changed")
    if "programs" in baseline["state"]:
        result["programs_status"] = (
            "unchanged" if observed["programs"] == baseline["state"]["programs"] else "changed")
    if "catalog" in baseline["state"]:
        result["catalog_status"] = "unchanged" if observed["catalog"] == baseline["state"]["catalog"] else "changed"
        result["table_coverage"] = ("all-tables-selected" if all(
            state["catalog"]["table_count"] == state["catalog"]["selected_table_count"]
            for state in (baseline["state"], observed)) else "selected-tables-only")
    baseline_state = dict(baseline["state"])
    if baseline_state.get("sequences", {}).get("schema_version") == "shared-table-sequences/1":
        del baseline_state["sequences"]
    if "sequences" in baseline_state:
        result["sequences_status"] = (
            "unchanged" if observed["sequences"] == baseline_state["sequences"] else "changed")
    compared = {key: observed[key] for key in baseline_state}
    result.update(status="unchanged" if compared == baseline_state else "changed",
                  observed_sha256=digest(observed), relation_count=len(observed["relations"]))
    return result


def shared_outcome(cleanup):
    proof = cleanup.get(KEY)
    if proof is None:
        return "not-run"
    fields = {"scope", "selection_sha256", "baseline_sha256", "status"}
    statuses = {key for key in ("authorization_status", "definitions_status", "sequences_status", "catalog_status", "programs_status")
                if isinstance(proof, dict) and key in proof}
    fields |= statuses
    if "catalog_status" in statuses:
        fields.add("table_coverage")
    if isinstance(proof, dict) and proof.get("status") in ("unchanged", "changed"):
        fields |= {"observed_sha256", "relation_count"}
    if (not isinstance(proof, dict) or set(proof) != fields or
            proof["scope"] != "selected-shared-table-data" or
            proof["status"] not in ("unchanged", "changed", "unavailable") or
            "catalog_status" in statuses and (
                proof.get("table_coverage") not in ("unavailable", "selected-tables-only", "all-tables-selected") or
                (proof["catalog_status"] == "unavailable") != (proof["table_coverage"] == "unavailable")) or
            any(proof[key] not in ("unchanged", "changed", "unavailable") or
                proof[key] == "changed" and proof["status"] != "changed" or
                proof["status"] == "unavailable" and proof[key] != "unavailable" for key in statuses) or
            any(not isinstance(proof[key], str) or not DIGEST.fullmatch(proof[key])
                for key in fields if key.endswith("_sha256")) or
            ("relation_count" in fields and (type(proof["relation_count"]) is not int or
                                             not 1 <= proof["relation_count"] <= 64))):
        raise ValueError("shared state measurement is invalid")
    return "fail" if proof["status"] == "changed" else "not-run"


def cleanup_outcome(cleanup):
    import finalize_artifacts
    import finalizer_execution
    import retained_read_source
    import disabled_mode_source
    import optional_resource_cleanup
    import optional_retention
    import registry_preservation_source

    finalize_artifacts.validate_recovery_measurement(cleanup)
    finalizer_execution.validate_measurement(cleanup)
    optional_resource_cleanup.validate_recovery_measurement(cleanup)
    inventory = cleanup.get("owned_inventory")
    if inventory is not None:
        artifacts = inventory.get("artifacts") if isinstance(inventory, dict) else None
        optional = inventory.get("optional_resources") if isinstance(inventory, dict) else None
        tools = inventory.get("tool_resources") if isinstance(inventory, dict) else None
        tool_proof = cleanup.get("tool_sources")
        expected_tools = tool_proof.get("owned", []) if isinstance(tool_proof, dict) else []
        optional_proof = cleanup.get("optional_owned_resources")
        retained = any(isinstance(item, dict) and item.get("outcome") == "retained" for item in optional) if isinstance(optional, list) else False
        if (not isinstance(inventory, dict) or
                set(inventory) != {"scope", "artifacts", "optional_resources", "tool_resources"} or
                inventory["scope"] != "independently-read-owned-inventory" or
                not isinstance(artifacts, dict) or not artifacts or
                set(artifacts) != set(cleanup.get("states", {})) or
                any(not isinstance(item, dict) or set(item) != {"repository_uri", "tag", "digest", "state"} or
                    not all(isinstance(item[key], str) and item[key] for key in item) or
                    item["state"] != cleanup["states"][component]
                    for component, item in artifacts.items()) or
                not isinstance(optional, list) or
                (optional_proof is None and bool(optional)) or
                (optional_proof is not None and (
                    not isinstance(optional_proof, dict) or len(optional) != optional_proof.get("count") or
                    digest(optional) != optional_proof.get("receipts_sha256") or
                    optional_proof.get("scope") != ("independent-owned-resource-disposition" if retained else
                                                     "independent-owned-resource-absence") or
                    optional_proof.get("remaining_cost") != ("shared database cost unverified" if retained else None))) or
                any(not isinstance(item, dict) or
                    not isinstance(item.get("resources"), dict) or not item["resources"] or
                    item.get("outcome") not in ("absent", "retained") or
                    not isinstance(item.get("intent_sha256"), str) or
                    not DIGEST.fullmatch(item["intent_sha256"])
                    for item in optional) or
                any(item.get("outcome") == "retained" and (
                    not isinstance(item.get("retention"), dict) or
                    not isinstance(item["retention"].get("policy"), dict) or
                    item["retention"]["policy"].get("remaining_cost") != optional_retention.COST or
                    item["retention"]["policy"].get("intent_sha256") != item.get("intent_sha256") or
                    item["retention"]["policy"].get("namespace") != item.get("resources", {}).get("kubernetes_namespace") or
                    not isinstance(item["retention"].get("acceptance"), dict) or
                    set(item["retention"]["acceptance"]) != {
                        "document_sha256", "accepted_plan_hash", "accepted_plan_version", "flow_id_sha256",
                        "accepted_decision_sha256", "requirement_revision", "accepted_at", "record_sha256"} or
                    type(item["retention"]["acceptance"].get("accepted_plan_version")) is not int or
                    item["retention"]["acceptance"]["accepted_plan_version"] < 1 or
                    any(not isinstance(value, str) or not DIGEST.fullmatch(value)
                        for key, value in item["retention"]["acceptance"].items()
                        if key not in ("accepted_at", "accepted_plan_version")))
                    for item in optional if isinstance(item, dict)) or
                not isinstance(tools, list) or tools != expected_tools):
            raise ValueError("owned cleanup inventory differs from independent readback")

    untagged = registry_preservation_source.untagged_outcome(cleanup)
    outcomes = (shared_outcome(cleanup), retained_read_source.cleanup_outcome(cleanup),
                disabled_mode_source.cleanup_outcome(cleanup), registry_preservation_source.outcome(cleanup), untagged)
    if "fail" in outcomes:
        return "fail"
    shared = cleanup.get(KEY, {})
    if (inventory is None or not isinstance(shared, dict) or shared.get("status") != "unchanged" or
            shared.get("table_coverage") != "all-tables-selected" or
            any(shared.get(field) != "unchanged" for field in (
                "authorization_status", "definitions_status", "sequences_status", "catalog_status", "programs_status")) or
            untagged != "pass" or registry_preservation_source.MEASUREMENT not in cleanup or
            any(row["status"] != "unchanged" for row in cleanup[registry_preservation_source.MEASUREMENT]["repositories"].values()) or
            any(state != "absent" for state in cleanup["states"].values()) or
            any(item["outcome"] != "absent" for item in inventory["optional_resources"]) or
            ("finalizer_execution" in cleanup and cleanup["finalizer_execution"]["status"] != "complete") or
            ("optional_removal_execution" in cleanup and cleanup["optional_removal_execution"]["status"] != "complete") or
            ("retained_reads" in cleanup and cleanup["retained_reads"]["status"] != "verified") or
            ("disabled_mode" in cleanup and any(cleanup["disabled_mode"][phase]["status"] != "disabled"
                                                   for phase in ("before", "after"))) or
            ("tool_sources" in cleanup and (cleanup["tool_sources"].get("status") != "absent" or
                                           cleanup["tool_sources"].get("unverified_sources")))):
        return "not-run"
    return "pass"
