"""Real PostgreSQL enforces product ownership without widening existing vault rows."""

import psycopg2
import pytest

from tests.migrations.conftest_postgres import downgrade, upgrade


def test_product_credential_migration_is_isolated_and_rollback_does_not_widen(pg_url):
    upgrade(pg_url, "197_l5_security_repair_attempts")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("""INSERT INTO organizations(id,name,aws_accounts,role_mappings,settings,created_at)
            VALUES ('tenant','Example','[]','{}','{}',now()),('other','Other','[]','{}','{}',now())""")
        cursor.execute("""INSERT INTO products(tenant_id,id,name,purpose,intended_users,owner_user_id,starting_point,created_by)
            VALUES ('tenant','product','Example','Example','[]','owner','idea','owner')""")
        cursor.execute("INSERT INTO projects(tenant_id,id,name,owner_user_id) VALUES ('tenant','project','Base','owner')")
        cursor.execute("""INSERT INTO product_project_bindings
            (tenant_id,id,product_id,project_id,is_base,relationship_revision,mapping_version,source_connection_id,provenance)
            VALUES ('tenant','binding','product','project',true,1,'profile-registry-1','adp.profile','{}')""")
        cursor.execute("""INSERT INTO user_credentials(id,org_id,service,credential_type,label,secret_arn)
            VALUES ('existing','tenant','aws','aws_role','Existing','fixture')""")
    upgrade(pg_url, "198_product_aws_credentials")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT product_id FROM user_credentials WHERE id='existing'")
        assert cursor.fetchone() == (None,)
        cursor.execute("""INSERT INTO user_credentials(id,org_id,product_id,service,credential_type,label,secret_arn)
            VALUES ('shared','tenant','product','aws','aws_role','Shared','fixture')""")
    for tenant, team in (("other", None), ("tenant", "a-team")):
        with pytest.raises(psycopg2.IntegrityError), psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """INSERT INTO user_credentials(id,org_id,product_id,team_id,service,credential_type,label,secret_arn)
                VALUES ('invalid',%s,'product',%s,'aws','aws_role','Invalid','fixture')""",
                (tenant, team),
            )
    with pytest.raises(psycopg2.IntegrityError), psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("""INSERT INTO user_credentials(id,org_id,product_id,service,credential_type,label,secret_arn)
            VALUES ('duplicate','tenant','product','aws','aws_role','Shared','fixture')""")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("UPDATE user_credentials SET expires_at=now() WHERE id='shared'")
        cursor.execute("""INSERT INTO user_credentials(id,org_id,product_id,service,credential_type,label,secret_arn)
            VALUES ('replacement','tenant','product','aws','aws_role','Shared','fixture')""")
    with pytest.raises(AssertionError, match="Remove product AWS connection records"):
        downgrade(pg_url, "197_l5_security_repair_attempts")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT product_id FROM user_credentials WHERE id='shared'")
        assert cursor.fetchone() == ("product",)
        cursor.execute("DELETE FROM user_credentials WHERE product_id='product'")
    downgrade(pg_url, "197_l5_security_repair_attempts")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT label FROM user_credentials WHERE id='existing'")
        assert cursor.fetchone() == ("Existing",)
