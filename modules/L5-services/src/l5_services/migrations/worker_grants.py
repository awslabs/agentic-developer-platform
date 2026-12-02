"""Reconcile existing L5 worker table access in the owner's migration transaction.

Role creation and IAM membership remain the operator bootstrap's responsibility.
This grants only missing table CRUD, never public-schema default privileges.
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection


RECONCILE_WORKER_GRANTS_SQL = """
DO $l5_worker_grants$
DECLARE
    worker record;
    relation record;
    missing text;
BEGIN
    SELECT * INTO worker FROM pg_roles WHERE rolname = 'adp_l5_worker';
    IF NOT FOUND THEN
        RETURN;
    END IF;
    IF NOT worker.rolcanlogin OR worker.rolsuper OR worker.rolinherit
       OR worker.rolcreatedb OR worker.rolcreaterole
       OR worker.rolreplication OR worker.rolbypassrls THEN
        RAISE EXCEPTION 'L5 worker grant reconciliation: unexpected role attributes';
    END IF;
    IF (SELECT count(*) FROM pg_auth_members WHERE member = worker.oid) <> 1
       OR NOT EXISTS (
           SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
           WHERE m.member = worker.oid AND r.rolname = 'rds_iam' AND NOT m.admin_option
       ) THEN
        RAISE EXCEPTION 'L5 worker grant reconciliation: unexpected role memberships';
    END IF;
    IF NOT has_database_privilege(worker.oid, current_database(), 'CONNECT')
       OR NOT has_schema_privilege(worker.oid, 'public', 'USAGE') THEN
        RAISE EXCEPTION 'L5 worker grant reconciliation: bootstrap scope missing';
    END IF;
    IF has_database_privilege(worker.oid, current_database(), 'CREATE')
       OR EXISTS (
           SELECT 1 FROM pg_namespace
           WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
             AND has_schema_privilege(worker.oid, oid, 'CREATE')
       ) THEN
        RAISE EXCEPTION 'L5 worker grant reconciliation: unexpected creation privileges';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT starts_with(c.relname, 'l5_')
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND (has_table_privilege(worker.oid, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
               OR has_any_column_privilege(worker.oid, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))
    ) THEN
        RAISE EXCEPTION 'L5 worker grant reconciliation: protected relation access exists';
    END IF;

    FOR relation IN
        SELECT c.oid, c.relname
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND starts_with(c.relname, 'l5_')
          AND c.relkind IN ('r', 'p')
        ORDER BY c.relname
    LOOP
        SELECT string_agg(privilege, ', ' ORDER BY ordinal) INTO missing
        FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'])
             WITH ORDINALITY AS rights(privilege, ordinal)
        WHERE NOT has_table_privilege(worker.oid, relation.oid, privilege);
        IF missing IS NOT NULL THEN
            EXECUTE 'GRANT ' || missing || ' ON TABLE public.'
                    || quote_ident(relation.relname) || ' TO adp_l5_worker';
        END IF;
    END LOOP;
END
$l5_worker_grants$;
"""


def reconcile_worker_grants(connection: Connection) -> None:
    """Run after migrations without committing or changing bootstrap authority.

    Alembic's offline PostgreSQL bind emits the same SQL for later execution.
    SQLite has no PostgreSQL roles or grants and requires no reconciliation.
    """
    if connection.dialect.name == "postgresql":
        connection.execute(text(RECONCILE_WORKER_GRANTS_SQL))
