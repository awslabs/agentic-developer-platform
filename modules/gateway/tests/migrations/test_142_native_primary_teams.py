"""Real upgrade coverage for native primary-team repair and concurrent writers."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from alembic.config import Config
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, downgrade, run_alembic, upgrade

PREVIOUS = "141_normalize_environments"
REVISION = "142_native_primary_teams"
OBSERVED_AT = datetime(2030, 1, 1, tzinfo=UTC)


def seed_organization(cursor, org_id="native", status=None):
    cursor.execute(
        "INSERT INTO organizations (id, name, aws_accounts, role_mappings, settings, created_at) VALUES (%s, %s, '[]', '{}', %s, %s)",
        (org_id, org_id, Json({} if status is None else {"status": status}), OBSERVED_AT),
    )
    cursor.execute(
        "INSERT INTO departments (id, org_id, name, created_at) VALUES (%s, %s, 'Default', %s)",
        (org_id + "-dept", org_id, OBSERVED_AT),
    )
    for name in ("default", "other"):
        cursor.execute(
            "INSERT INTO teams (id, org_id, department_id, name, created_at) VALUES (%s, %s, %s, %s, %s)",
            (org_id + "-" + name, org_id, org_id + "-dept", name, OBSERVED_AT),
        )


def seed_user(
    cursor,
    user_id,
    *,
    org="native",
    team=None,
    active=True,
    revoked=False,
    via="admin_create",
    role="member",
    kind="human",
    shadow=False,
    subject=True,
    username=None,
    membership=True,
    membership_org=None,
):
    cursor.execute(
        "INSERT INTO users (id, org_id, team_id, email, role, user_kind, is_shadow, cognito_sub, cognito_username, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            user_id,
            org,
            org + "-default" if team is None else team,
            user_id + "@example.com",
            role,
            kind,
            shadow,
            user_id + "-sub" if subject else None,
            user_id + "@example.com" if username is None else username,
            OBSERVED_AT,
        ),
    )
    if membership:
        cursor.execute(
            "INSERT INTO tenant_memberships (id, user_id, tenant_id, role, is_active, revoked_at, joined_via, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (str(uuid4()), user_id, membership_org or org, role, active, OBSERVED_AT if revoked else None, via, OBSERVED_AT),
        )


def seed_team_membership(cursor, user_id, *, team="native-default", primary=True):
    membership_id = str(uuid4())
    cursor.execute(
        "INSERT INTO team_memberships (id, user_id, team_id, org_id, role, is_primary, source, external_id, created_at) "
        "VALUES (%s, %s, %s, 'native', 'lead', %s, 'admin', 'retained-provenance', %s)",
        (membership_id, user_id, team, primary, OBSERVED_AT),
    )
    return membership_id


def seed_cognito_link(cursor, user_id, subject):
    cursor.execute(
        "INSERT INTO user_identities (id, user_id, org_id, team_id, provider, provider_user_id, verification_method, created_at) "
        "VALUES (%s, %s, 'native', 'native-default', 'cognito', %s, 'admin_attested', %s)",
        (str(uuid4()), user_id, subject, OBSERVED_AT),
    )


def snapshot(cursor, table):
    assert table in {"organizations", "departments", "teams", "users", "tenant_memberships", "team_memberships", "user_identities"}
    cursor.execute(f"SELECT row_to_json(row)::text FROM {table} row ORDER BY id")
    return cursor.fetchall()


def test_native_primary_migration_extends_current_head():
    config = Config(str(GATEWAY_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(GATEWAY_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["156_join_integration_rc"]
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS


def test_upgrade_repairs_only_eligible_native_primaries_and_retains_all_other_state(pg_url):
    upgrade(pg_url, PREVIOUS)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        seed_organization(cursor)
        seed_organization(cursor, "other-org")
        seed_organization(cursor, "archived", "archived")
        seed_organization(cursor, "unknown-state", "pending")
        seed_user(cursor, "eligible-default")
        seed_user(cursor, "eligible-custom", team="native-other", role="org_admin")
        seed_user(cursor, "revoked", revoked=True)
        seed_user(cursor, "inactive", active=False)
        seed_user(cursor, "unplaced", membership=False)
        seed_user(cursor, "other-membership", membership_org="other-org")
        seed_user(cursor, "other-provenance", via="org_membership")
        seed_user(cursor, "shadow", shadow=True)
        seed_user(cursor, "bot", kind="bot")
        seed_user(cursor, "unbound", subject=False)
        seed_user(cursor, "empty-username", username=" ")
        seed_user(cursor, "broker", username="GitHub_123456")
        seed_user(cursor, "missing-team", team="deleted-team")
        seed_user(cursor, "empty-team", team="")
        seed_user(cursor, "cross-org-team", team="other-org-default")
        seed_user(cursor, "archived-user", org="archived")
        seed_user(cursor, "unknown-state-user", org="unknown-state")
        seed_user(cursor, "duplicate-name-a", username="Ambiguous@example.com")
        seed_user(cursor, "duplicate-name-b", username="ambiguous@example.com")
        seed_user(cursor, "conflicting-link")
        seed_cognito_link(cursor, "conflicting-link", "another-login-sub")
        seed_user(cursor, "same-org-linked")
        seed_user(cursor, "linked-sibling", subject=False)
        seed_cognito_link(cursor, "linked-sibling", "same-org-linked-sub")
        seed_user(cursor, "existing-primary")
        seed_team_membership(cursor, "existing-primary")
        seed_user(cursor, "existing-nonprimary")
        seed_team_membership(cursor, "existing-nonprimary", team="native-other", primary=False)
        preserved = {
            table: snapshot(cursor, table) for table in ("organizations", "departments", "teams", "users", "tenant_memberships", "user_identities")
        }
        existing_teams = snapshot(cursor, "team_memberships")

    upgrade(pg_url, REVISION)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchall() == [(REVISION,)]
        cursor.execute(
            "SELECT user_id, team_id, org_id, role, is_primary, source FROM team_memberships "
            "WHERE user_id IN ('eligible-custom', 'eligible-default') ORDER BY user_id"
        )
        assert cursor.fetchall() == [
            ("eligible-custom", "native-other", "native", "member", True, "admin"),
            ("eligible-default", "native-default", "native", "member", True, "admin"),
        ]
        cursor.execute(
            "SELECT row_to_json(row)::text FROM team_memberships row WHERE user_id NOT IN ('eligible-custom', 'eligible-default') ORDER BY id"
        )
        assert cursor.fetchall() == existing_teams
        repaired_teams = snapshot(cursor, "team_memberships")
        for table, expected in preserved.items():
            assert snapshot(cursor, table) == expected

    # Re-run the actual migration, not merely Alembic's already-at-head no-op.
    # Downgrade retains assignments because later admin writes may depend on them.
    downgrade(pg_url, PREVIOUS)
    upgrade(pg_url, REVISION)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        assert snapshot(cursor, "team_memberships") == repaired_teams
        for table, expected in preserved.items():
            assert snapshot(cursor, table) == expected


@pytest.mark.parametrize("concurrent_write", ["team_assignment", "revocation"])
def test_upgrade_rechecks_after_waiting_for_a_native_user_writer(pg_url, concurrent_write):
    upgrade(pg_url, PREVIOUS)
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        seed_organization(cursor)
        seed_user(cursor, "concurrent")

    writer = psycopg2.connect(pg_url)
    try:
        with writer.cursor() as cursor:
            cursor.execute("SELECT id FROM users WHERE id = 'concurrent' FOR UPDATE")
        with ThreadPoolExecutor(max_workers=1) as executor:
            migration = executor.submit(run_alembic, pg_url, "upgrade", REVISION)
            try:
                deadline = time.monotonic() + 30
                waiting = False
                while time.monotonic() < deadline:
                    with psycopg2.connect(pg_url) as observer, observer.cursor() as cursor:
                        cursor.execute(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                            "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock' AND query LIKE 'SELECT u.id%%FROM users u%%')"
                        )
                        waiting = cursor.fetchone()[0]
                    if waiting or migration.done():
                        break
                    time.sleep(0.05)
                assert waiting, "Migration must serialize with canonical membership writers"
                with writer.cursor() as cursor:
                    if concurrent_write == "team_assignment":
                        seed_team_membership(cursor, "concurrent")
                    else:
                        cursor.execute(
                            "UPDATE tenant_memberships SET is_active = false, revoked_at = %s WHERE user_id = 'concurrent'",
                            (OBSERVED_AT,),
                        )
                writer.commit()
            finally:
                writer.rollback()  # Release the lock even when an assertion fails.
            completed = migration.result(timeout=30)
        assert completed.returncode == 0, completed.stderr
    finally:
        writer.close()

    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT source, role, is_primary FROM team_memberships WHERE user_id = 'concurrent'")
        assert cursor.fetchall() == ([("admin", "lead", True)] if concurrent_write == "team_assignment" else [])
        cursor.execute("SELECT is_active, revoked_at FROM tenant_memberships WHERE user_id = 'concurrent'")
        assert cursor.fetchone() == ((True, None) if concurrent_write == "team_assignment" else (False, OBSERVED_AT))
