"""Real forward upgrades preserve native identities and existing Product history."""

import hashlib
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import Json

from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, upgrade
from tests.migrations.test_142_native_primary_teams import OBSERVED_AT, seed_organization, seed_user

HEAD = "156_join_integration_rc"
LIVE_HEAD = "145_merge_request_logs"
MAIN_HEAD = "155_l5_publication_retry"
IDENTITIES = (("member-a", "native"), ("member-b", "native"), ("outsider", "other"))
TABLES = (
    "organizations",
    "departments",
    "teams",
    "users",
    "tenant_memberships",
    "team_memberships",
    "user_identities",
    "products",
    "projects",
    "product_project_bindings",
    "product_changes",
    "product_operations",
    "orchestration_flows",
    "usage_logs",
)


def rows(cursor, table):
    assert table in TABLES
    cursor.execute(sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY id").format(sql.Identifier(table)))
    return {row[0]["id"]: row[0] for row in cursor.fetchall()}


def snapshot(cursor):
    return {table: rows(cursor, table) for table in TABLES}


def schema_snapshot(cursor):
    cursor.execute(
        "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    )
    columns = cursor.fetchall()
    cursor.execute("SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY tablename, indexname")
    return columns, cursor.fetchall()


def seed(cursor, starting_revision):
    seed_organization(cursor)
    seed_organization(cursor, "other")
    for user, org in IDENTITIES:
        seed_user(cursor, user, org=org)
        cursor.execute(
            "INSERT INTO user_identities (id,user_id,org_id,team_id,provider,provider_user_id,verification_method,created_at) "
            "VALUES (%s,%s,%s,%s,'cognito',%s,'admin_attested',%s)",
            ("identity-" + user, user, org, org + "-default", user + "-sub", OBSERVED_AT),
        )
        if starting_revision == LIVE_HEAD:
            # These rows were already repaired on the deployed branch. Their IDs
            # and all fields must survive; native142 must not run again.
            cursor.execute(
                "INSERT INTO team_memberships (id,user_id,team_id,org_id,role,is_primary,source,created_at) "
                "VALUES (%s,%s,%s,%s,'member',true,'admin',%s)",
                ("primary-" + user, user, org + "-default", org, OBSERVED_AT),
            )
    for name, owner, revisions in (("one", "member-a", 2), ("two", "member-b", 1)):
        project = "project-" + name
        cursor.execute(
            "INSERT INTO products (tenant_id,id,name,purpose,intended_users,owner_user_id,starting_point,created_by,goals,provenance,revision) "
            "VALUES ('native',%s,%s,'Retained purpose',%s,%s,'idea',%s,%s,'[]',%s)",
            (name, "Existing " + name, Json(["ordinary members"]), owner, owner, Json([{"text": "Retained goal"}]), revisions),
        )
        cursor.execute(
            "INSERT INTO projects (tenant_id,id,name,owner_user_id,configuration,provenance) VALUES ('native',%s,%s,%s,%s,'[]')",
            (project, "Original " + name, owner, Json({"retained": name})),
        )
        cursor.execute(
            "INSERT INTO product_project_bindings (tenant_id,id,product_id,project_id,relationship_revision,"
            "mapping_version,source_connection_id,provenance) "
            "VALUES ('native',%s,%s,%s,1,'profile-registry-1','adp.profile',%s)",
            ("binding-" + name, name, project, Json({"retained": name})),
        )
        cursor.execute(
            "INSERT INTO orchestration_flows (id,org_id,slug,title,state,product_id) VALUES (%s,'native',%s,'Retained flow','pending',%s)",
            ("flow-" + name, "flow-" + name, name),
        )
        if starting_revision == MAIN_HEAD:
            cursor.execute("UPDATE projects SET budget_meter_initialized = true WHERE id = %s", (project,))
            cursor.execute("UPDATE product_project_bindings SET is_base = true WHERE id = %s", ("binding-" + name,))
            cursor.execute("UPDATE orchestration_flows SET project_id = %s WHERE id = %s", (project, "flow-" + name))
        for revision in range(1, revisions + 1):
            operation = f"operation-{name}-{revision}"
            digest = hashlib.sha256(operation.encode()).hexdigest()
            retained = {"product_id": name, "project_id": project, "revision": revision, "owner": owner}
            cursor.execute(
                "INSERT INTO product_operations (tenant_id,id,product_id,project_id,actor_id,operation,key_hash,"
                "request_hash,state,request,receipt,expires_at) "
                "VALUES ('native',%s,%s,%s,%s,'profile.save',%s,%s,'succeeded',%s,%s,%s)",
                (operation, name, project, owner, digest, digest, Json(retained), Json(retained), OBSERVED_AT + timedelta(days=1)),
            )
            cursor.execute(
                "INSERT INTO product_changes (tenant_id,id,product_id,project_id,revision,schema_version,actor_id,operation_id,"
                "changed_paths,snapshot,source_revisions,relationship_versions) "
                "VALUES ('native',%s,%s,%s,%s,'1.0',%s,%s,%s,%s,'[]','[]')",
                (f"change-{name}-{revision}", name, project, revision, owner, operation, Json(["purpose"]), Json(retained)),
            )
        cursor.execute(
            "INSERT INTO usage_logs (id,org_id,timestamp,department_id,team_id,user_id,account_type,model,"
            "input_tokens,output_tokens,cost_usd,latency_ms,status_code) "
            "VALUES (%s,'native',%s,'native-dept','native-default',%s,'human','fixture-model',5,7,0.012345,32,200)",
            ("usage-" + name, OBSERVED_AT, owner),
        )


def assert_preserved(before, after, starting_revision, *, new_base=False):
    changed = {"team_memberships", "projects", "product_project_bindings", "orchestration_flows", "usage_logs"}
    for table in set(TABLES) - changed:
        assert after[table] == before[table], table
    if starting_revision == LIVE_HEAD:
        assert after["team_memberships"] == before["team_memberships"]
    else:
        assert before["team_memberships"] == {}
    primaries = sorted((r["user_id"], r["org_id"], r["team_id"], r["role"], r["is_primary"], r["source"]) for r in after["team_memberships"].values())
    assert primaries == sorted((user, org, org + "-default", "member", True, "admin") for user, org in IDENTITIES)
    additions = {
        "projects": {"budget_meter_initialized"},
        "product_project_bindings": {"is_base"},
        "orchestration_flows": {"project_id"},
        "usage_logs": {"product_id", "project_id", "flow_id"},
    }
    for table, allowed in additions.items():
        for identity, original in before[table].items():
            current = after[table][identity]
            assert {key: current[key] for key in original} == original, (table, identity)
            assert set(current) == set(original) | allowed, table
        extra = set(after[table]) - set(before[table])
        assert len(extra) == (1 if new_base and table in {"projects", "product_project_bindings"} else 0)
    for project in before["projects"]:
        assert after["projects"][project]["budget_meter_initialized"] is (starting_revision == MAIN_HEAD)
    assert after["product_project_bindings"]["binding-one"]["is_base"] is True
    assert after["product_project_bindings"]["binding-two"]["is_base"] is (not new_base)
    for name in ("one", "two"):
        expected_project = str(uuid5(NAMESPACE_URL, "adp:base-project:native:two")) if new_base and name == "two" else "project-" + name
        assert after["orchestration_flows"]["flow-" + name]["project_id"] == expected_project
        assert all(after["usage_logs"]["usage-" + name][field] is None for field in ("product_id", "project_id", "flow_id"))
    if new_base:
        project_id = str(uuid5(NAMESPACE_URL, "adp:base-project:native:two"))
        binding_id = str(uuid5(NAMESPACE_URL, f"adp:base-binding:{project_id}"))
        project, binding = after["projects"][project_id], after["product_project_bindings"][binding_id]
        assert (project["tenant_id"], project["owner_user_id"], project["name"], project["configuration"]) == ("native", "member-b", "Base", {})
        assert (binding["tenant_id"], binding["product_id"], binding["project_id"], binding["is_base"]) == ("native", "two", project_id, True)
        assert binding["provenance"] == {"source": "base-project-migration"}


def test_release_joins_both_unmodified_migration_lineages():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_heads() == [HEAD]
    assert set(scripts.get_revision(HEAD).down_revision) == {LIVE_HEAD, MAIN_HEAD}
    assert scripts.get_revision("142_native_primary_teams").down_revision == "141_normalize_environments"
    assert set(scripts.get_revision("144_merge_flow_native").down_revision) == {"143_flow_read_revisions", "142_native_primary_teams"}
    assert set(scripts.get_revision(LIVE_HEAD).down_revision) == {"144_request_logs", "144_merge_flow_native"}
    assert scripts.get_revision(MAIN_HEAD).down_revision == "154_l5_finops_ownership"


@pytest.mark.parametrize("starting_revision", [LIVE_HEAD, MAIN_HEAD])
def test_both_real_upgrade_paths_preserve_native_identities_and_product_history(pg_url, starting_revision):
    upgrade(pg_url, starting_revision)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        seed(cursor, starting_revision)
        before, schema_before = snapshot(cursor), schema_snapshot(cursor)
    upgrade(pg_url)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchall() == [(HEAD,)]
        after, schema_after = snapshot(cursor), schema_snapshot(cursor)
        assert_preserved(before, after, starting_revision)
        if starting_revision == MAIN_HEAD:
            assert schema_after == schema_before  # Native repair and merge add no DDL.
        cursor.execute(
            "SELECT to_regclass('l5_service_publication_retry_receipts'), to_regclass('product_gitlab_homes'), to_regclass('project_runs')"
        )
        assert all(cursor.fetchone())
    upgrade(pg_url)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        assert snapshot(cursor) == after
        assert schema_snapshot(cursor) == schema_after
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchall() == [(HEAD,)]


def test_live_upgrade_adds_only_deterministic_base_for_an_ineligible_archived_project(pg_url):
    upgrade(pg_url, LIVE_HEAD)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        seed(cursor, LIVE_HEAD)
        cursor.execute("UPDATE projects SET archived_at = %s WHERE id = 'project-two'", (OBSERVED_AT,))
        before = snapshot(cursor)
    upgrade(pg_url)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        after = snapshot(cursor)
        assert_preserved(before, after, LIVE_HEAD, new_base=True)
    upgrade(pg_url)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        assert snapshot(cursor) == after
