"""Both previously deployed schemas can reach the combined integration build."""

import psycopg2
import pytest

from tests.migrations.conftest_postgres import upgrade


@pytest.mark.parametrize("starting_revision", ["142_native_primary_teams", "143_flow_read_revisions"])
def test_existing_releases_upgrade_without_replacing_their_schema(pg_url, starting_revision):
    upgrade(pg_url, starting_revision)
    upgrade(pg_url, "head")
    upgrade(pg_url, "head")
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchall() == [("144_merge_flow_native",)]
        cursor.execute("SELECT to_regclass('orchestration_read_revisions'), to_regclass('team_memberships')")
        assert cursor.fetchone() == ("orchestration_read_revisions", "team_memberships")
        cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname='adp_flow_revision_update' AND tgrelid='orchestration_flows'::regclass")
        assert cursor.fetchone() == (1,)
