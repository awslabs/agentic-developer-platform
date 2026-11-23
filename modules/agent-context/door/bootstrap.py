"""Create only the selected Door database and role; refuse foreign ownership.

The short-lived bootstrap Job uses IAM for the exact RDS master user. Gateway
bootstrap has already granted that user rds_iam, which disables password login.
Door and migration pods use a separate database role through IAM authentication.
"""
from __future__ import annotations

import os
import re
import sys

from psycopg2 import sql


def bootstrap(connection, *, database: str, role: str, owner: str):
    if not all(re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value) for value in (database, role)) or not owner:
        raise ValueError("Invalid Door database ownership binding")
    connection.autocommit = True
    with connection.cursor() as cursor:
        # Session lock serializes retries without changing any gateway schema.
        cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", (owner,))
        cursor.execute("SELECT oid, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
                       "shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname = %s", (role,))
        existing = cursor.fetchone()
        if existing:
            if any(existing[1:6]) or existing[6] != owner:
                raise ValueError("Door database role belongs to another installation")
            cursor.execute("SELECT granted.rolname FROM pg_auth_members m JOIN pg_roles granted ON granted.oid = m.roleid "
                           "JOIN pg_roles member ON member.oid = m.member WHERE member.rolname = %s", (role,))
            if any(row[0] != "rds_iam" for row in cursor.fetchall()):
                raise ValueError("Door database role has unrelated memberships")
        else:
            cursor.execute("BEGIN")
            try:
                cursor.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
                cursor.execute(sql.SQL("COMMENT ON ROLE {} IS %s").format(sql.Identifier(role)), (owner,))
                cursor.execute("COMMIT")
            except Exception:
                cursor.execute("ROLLBACK")
                raise
        # PostgreSQL 16 CREATEROLE grants the creator ADMIN but not SET by
        # default. RDS masters are not PostgreSQL superusers. Give that exact
        # master SET on only the owned, unprivileged application role before
        # CREATE DATABASE OWNER; no application role receives master rights.
        cursor.execute("SELECT current_user, current_setting('server_version_num')::integer")
        master, version = cursor.fetchone()
        grant = "GRANT {} TO {} WITH SET TRUE" if version >= 160000 else "GRANT {} TO {}"
        cursor.execute(sql.SQL(grant).format(sql.Identifier(role), sql.Identifier(master)))
        cursor.execute("SELECT pg_get_userbyid(datdba), shobj_description(oid, 'pg_database') "
                       "FROM pg_database WHERE datname = %s", (database,))
        existing = cursor.fetchone()
        if existing:
            # The owned role is created/commented atomically above. An unmarked
            # DB owned by that exact role is a retry after CREATE DATABASE.
            if existing[0] != role or existing[1] not in (None, owner):
                raise ValueError("Door database belongs to another installation")
        else:
            cursor.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(database), sql.Identifier(role)))
        cursor.execute(sql.SQL("COMMENT ON DATABASE {} IS %s").format(sql.Identifier(database)), (owner,))
        cursor.execute("SELECT 1 FROM pg_auth_members m JOIN pg_roles granted ON granted.oid = m.roleid "
                       "JOIN pg_roles member ON member.oid = m.member "
                       "WHERE granted.rolname = 'rds_iam' AND member.rolname = %s", (role,))
        if not cursor.fetchone():
            cursor.execute(sql.SQL("GRANT rds_iam TO {}").format(sql.Identifier(role)))
        cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", (owner,))


def main():
    import boto3
    import psycopg2

    token = boto3.client("rds", region_name=os.environ["AWS_REGION"]).generate_db_auth_token(
        DBHostname=os.environ["DB_HOST"], Port=5432,
        DBUsername=os.environ["RDS_MASTER_USERNAME"], Region=os.environ["AWS_REGION"])
    connection = psycopg2.connect(host=os.environ["DB_HOST"], port=5432, dbname="postgres",
                                  user=os.environ["RDS_MASTER_USERNAME"], password=token,
                                  sslmode="verify-full", sslrootcert="/etc/ssl/certs/rds-global-bundle.pem",
                                  connect_timeout=15)
    try:
        bootstrap(connection, database=os.environ["DB_NAME"], role=os.environ["DB_USER"],
                  owner=os.environ["DOOR_DATABASE_OWNER"])
    finally:
        connection.close()
    print("Door database ownership and IAM authentication verified")


def run():
    try:
        main()
    except Exception as error:
        # Neither secret material nor connection arguments enter Job logs.
        print(f"Door database bootstrap failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
