"""Register a run-owned cell against existing Product and worker identities."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import migration_receipt
import publish


ROOT = Path(__file__).resolve().parents[4]
ID = re.compile(r"[A-Za-z0-9_-]{1,255}\Z")
CELL_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
PREFIX = re.compile(r"[a-z0-9][a-z0-9_/-]{0,254}/\Z")
FIELDS = {"account", "region", "role", "label", "host", "database", "username", "ca_path",
          "registry_table", "tenant_id", "product_id", "project_id", "cell_id", "realm_id",
          "realm_revision", "database_ref", "role_ref", "object_prefix", "consumer", "role_arn",
          "audience", "migration_username", "writer_username", "reader_username"}


def selected(config):
    if (not isinstance(config, dict) or set(config) != FIELDS or
            any(not isinstance(config.get(key), str) or not ID.fullmatch(config[key]) for key in
                ("registry_table", "tenant_id", "product_id", "project_id", "consumer", "database_ref", "role_ref")) or
            any(not isinstance(config.get(key), str) or not CELL_ID.fullmatch(config[key]) for key in
                ("cell_id", "realm_id")) or
            type(config.get("realm_revision")) is not int or config["realm_revision"] < 1 or
            not isinstance(config.get("object_prefix"), str) or not PREFIX.fullmatch(config["object_prefix"]) or
            config.get("audience") not in ("shared", "private") or
            not re.fullmatch(r"[0-9]{12}", str(config.get("account"))) or
            not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", str(config.get("region"))) or
            not isinstance(config.get("role_arn"), str) or not re.fullmatch(
                rf"arn:aws:iam::{config['account']}:role/[A-Za-z0-9_+=,.@/-]+", config["role_arn"]) or
            any(not isinstance(config.get(key), str) or not migration_receipt.ROLE.fullmatch(config[key])
                for key in ("role", "username", "migration_username", "writer_username", "reader_username")) or
            len({config["migration_username"], config["writer_username"], config["reader_username"]}) != 3 or
            not isinstance(config.get("label"), str) or not config["label"] or
            not isinstance(config.get("host"), str) or not migration_receipt.HOST.fullmatch(config["host"]) or
            not isinstance(config.get("database"), str) or not migration_receipt.IDENTIFIER.fullmatch(config["database"]) or
            not isinstance(config.get("ca_path"), str) or not Path(config["ca_path"]).is_file()):
        raise ValueError("selected cell and IAM registration configuration is invalid")
    return config


def registered_worker(config, broker=publish.broker):
    response = json.loads(broker(config["label"], "aws", "dynamodb", "query", "--table-name",
                                 config["registry_table"], "--region", config["region"], "--index-name", "by-role-arn",
                                 "--key-condition-expression", "role_arn = :role",
                                 "--expression-attribute-values", json.dumps({":role": {"S": config["role_arn"]}}),
                                 "--limit", "2", "--output", "json"))
    items = response.get("Items")
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError("selected worker registration is missing or ambiguous")
    identity = items[0].get("agent_id", {}).get("S")
    if identity != config["consumer"]:
        raise ValueError("selected worker registration differs")
    current = json.loads(broker(config["label"], "aws", "dynamodb", "get-item", "--table-name",
                                config["registry_table"], "--region", config["region"],
                                "--key", json.dumps({"agent_id": {"S": identity}}),
                                "--consistent-read", "--output", "json")).get("Item", {})
    if any(current.get(field, {}).get("S") != value for field, value in
           (("agent_id", config["consumer"]), ("role_arn", config["role_arn"]),
            ("org_id", config["tenant_id"]), ("status", "active"), ("scope", "internal"))):
        raise ValueError("selected worker registration differs")
    role = json.loads(broker(config["label"], "aws", "iam", "get-role", "--role-name",
                             config["role_arn"].split("/")[-1], "--output", "json")).get("Role", {})
    if (role.get("Arn") != config["role_arn"] or not current.get("iam_role_id", {}).get("S") or
            role.get("RoleId") != current["iam_role_id"]["S"]):
        raise ValueError("registered worker IAM role differs")


def database(config, statement, execute=subprocess.run, broker=publish.broker):
    identity = json.loads(broker(config["label"], "aws", "sts", "get-caller-identity", "--output", "json"))
    if (identity.get("Account") != config["account"] or not isinstance(identity.get("Arn"), str) or
            not identity["Arn"].startswith(
                f"arn:aws:sts::{config['account']}:assumed-role/{config['role']}/")):
        raise ValueError("selected registration account or exact role differs")
    token = broker(config["label"], "aws", "rds", "generate-db-auth-token", "--hostname", config["host"],
                   "--port", "5432", "--username", config["username"], "--region", config["region"])
    if not isinstance(token, str) or not token:
        raise ValueError("selected registration IAM token is unavailable")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    environment.update(PGPASSWORD=token, PGSSLMODE="verify-full", PGSSLROOTCERT=config["ca_path"],
                       PGOPTIONS="-c statement_timeout=15000")
    arguments = ["psql", "-X", "-w", "-A", "-t", "-q", "--set=ON_ERROR_STOP=1"]
    for field in ("tenant_id", "product_id", "project_id", "cell_id", "realm_id", "realm_revision",
                  "database_ref", "role_ref", "object_prefix", "consumer", "audience",
                  "migration_username", "writer_username", "reader_username"):
        arguments.append(f"--set={field}={config[field]}")
    try:
        result = execute(arguments + ["--host", config["host"], "--port", "5432", "--username",
                                      config["username"], "--dbname", config["database"], "--file", "-"],
                         input=statement.encode(), env=environment, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("selected cell registration database operation failed") from None
    if len(result.stdout) > 8192:
        raise ValueError("selected cell readback exceeds bound")
    return result.stdout.decode().strip()


ROLES = """
SELECT count(*) FROM pg_catalog.pg_roles AS roles
WHERE roles.rolname IN (:'migration_username', :'writer_username', :'reader_username')
AND roles.rolcanlogin
AND NOT (roles.rolsuper OR roles.rolcreaterole OR roles.rolcreatedb OR roles.rolreplication OR roles.rolbypassrls)
AND (roles.rolname = :'migration_username' OR NOT roles.rolinherit)
AND EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members AS membership
            JOIN pg_catalog.pg_roles AS iam ON iam.oid = membership.roleid
            WHERE membership.member = roles.oid AND iam.rolname = 'rds_iam')
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members AS membership
                JOIN pg_catalog.pg_roles AS other ON other.oid = membership.roleid
                WHERE membership.member = roles.oid AND other.rolname <> 'rds_iam');
"""

INSERT_CELL = """
BEGIN;
INSERT INTO connector_cells (tenant_id, id, project_id, realm_id, realm_revision,
    database_ref, role_ref, object_prefix, workload_id, audience, routing_revision, state)
SELECT :'tenant_id', :'cell_id', :'project_id', :'realm_id', :'realm_revision'::bigint,
       :'database_ref', :'role_ref', :'object_prefix', :'consumer', :'audience', 1, 'active'
FROM projects AS project
JOIN product_project_bindings AS binding ON binding.tenant_id = project.tenant_id
  AND binding.project_id = project.id AND binding.product_id = :'product_id' AND binding.valid_to IS NULL
JOIN products AS product ON product.tenant_id = binding.tenant_id
  AND product.id = binding.product_id AND product.archived_at IS NULL
JOIN connector_policy_realms AS realm ON realm.tenant_id = project.tenant_id
  AND realm.project_id = project.id AND realm.id = :'realm_id'
  AND realm.revision = :'realm_revision'::bigint AND realm.state = 'active'
WHERE project.tenant_id = :'tenant_id' AND project.id = :'project_id'
  AND project.state = 'registered' AND project.archived_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM connector_cells AS competing
                  WHERE competing.tenant_id = :'tenant_id'
                    AND competing.project_id = :'project_id'
                    AND competing.id <> :'cell_id' AND competing.state = 'active')
ON CONFLICT DO NOTHING;
COMMIT;
"""

READ_CELL = """
SELECT json_build_object('tenant_id', cell.tenant_id, 'project_id', cell.project_id,
    'cell_id', cell.id, 'realm_id', cell.realm_id, 'realm_revision', cell.realm_revision,
    'database_ref', cell.database_ref, 'role_ref', cell.role_ref,
    'object_prefix', cell.object_prefix, 'consumer', cell.workload_id,
    'audience', cell.audience, 'state', cell.state, 'routing_revision', cell.routing_revision)
FROM connector_cells AS cell
JOIN projects AS project ON project.tenant_id = cell.tenant_id AND project.id = cell.project_id
  AND project.state = 'registered' AND project.archived_at IS NULL
JOIN product_project_bindings AS binding ON binding.tenant_id = cell.tenant_id
  AND binding.project_id = cell.project_id AND binding.product_id = :'product_id' AND binding.valid_to IS NULL
JOIN products AS product ON product.tenant_id = binding.tenant_id
  AND product.id = binding.product_id AND product.archived_at IS NULL
JOIN connector_policy_realms AS realm ON realm.tenant_id = cell.tenant_id
  AND realm.project_id = cell.project_id AND realm.id = cell.realm_id
  AND realm.revision = cell.realm_revision AND realm.state = 'active'
WHERE cell.tenant_id = :'tenant_id' AND cell.id = :'cell_id'
  AND NOT EXISTS (SELECT 1 FROM connector_cells AS competing
                  WHERE competing.tenant_id = cell.tenant_id
                    AND competing.project_id = cell.project_id
                    AND competing.id <> cell.id AND competing.state = 'active');
"""

READ_READINESS = """
SELECT json_build_object('project_state', project.state, 'archived', project.archived_at IS NOT NULL,
    'realm_active', EXISTS (SELECT 1 FROM connector_policy_realms AS realm
        WHERE realm.tenant_id = project.tenant_id AND realm.project_id = project.id
          AND realm.id = :'realm_id' AND realm.revision = :'realm_revision'::bigint AND realm.state = 'active'),
    'competing_cell', EXISTS (SELECT 1 FROM connector_cells AS cell
        WHERE cell.tenant_id = project.tenant_id AND cell.project_id = project.id
          AND cell.id <> :'cell_id' AND cell.state = 'active'))
FROM projects AS project
JOIN product_project_bindings AS binding ON binding.tenant_id = project.tenant_id
  AND binding.project_id = project.id AND binding.product_id = :'product_id' AND binding.valid_to IS NULL
JOIN products AS product ON product.tenant_id = binding.tenant_id
  AND product.id = binding.product_id AND product.archived_at IS NULL
WHERE project.tenant_id = :'tenant_id' AND project.id = :'project_id';
"""


def read_cell(config, read=database, worker=registered_worker):
    selected(config)
    worker(config)
    if read(config, ROLES) != "3":
        raise ValueError("three independent IAM-only database users are required")
    return _readback(config, read, worker)


def _readback(config, read, worker):
    observed = read(config, READ_CELL)
    expected = {key: config[key] for key in ("tenant_id", "project_id", "cell_id", "realm_id",
                                             "realm_revision", "database_ref", "role_ref", "object_prefix",
                                             "consumer", "audience")}
    expected.update(state="active", routing_revision=1)
    if not observed or json.loads(observed) != expected:
        raise ValueError("selected cell registration readback differs")
    worker(config)
    return expected


def register(config, read=database, worker=registered_worker):
    selected(config)
    worker(config)
    if read(config, ROLES) != "3":
        raise ValueError("three independent IAM-only database users are required")
    read(config, INSERT_CELL)
    return _readback(config, read, worker)


def initialize_private_realm(config, read=database):
    """Operator setup; source and Product ACL checks still govern every export."""
    selected(config)
    if config["audience"] != "private" or config["realm_revision"] != 1:
        raise ValueError("initial realm must be private at revision one")
    audience = f"product:{config['product_id']}:project:{config['project_id']}"
    source_ref = f"{audience}:current-source-access"
    evidence_ref = f"{audience}:current-product-membership"
    descriptor = {"version": 1, "audience_expression": audience, "policies": [
        {"ref": ref, "revision": 1, "visibility": "private", "audience_expression": audience}
        for ref in (source_ref, evidence_ref)]}
    encoded = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    # All identifiers were checked above; the descriptor contains no caller SQL.
    statement = f"""
BEGIN;
SELECT pg_advisory_xact_lock(hashtext(:'tenant_id'), hashtext(:'project_id'));
INSERT INTO connector_policy_realms (tenant_id, project_id, id, revision,
    descriptor_digest, descriptor, source_policy_ref, evidence_policy_ref, state, created_at)
SELECT project.tenant_id, project.id, :'realm_id', 1, '{digest}',
    '{encoded}'::jsonb, '{source_ref}', '{evidence_ref}', 'active', now()
FROM projects AS project
JOIN product_project_bindings AS binding ON binding.tenant_id = project.tenant_id
  AND binding.project_id = project.id AND binding.product_id = :'product_id' AND binding.valid_to IS NULL
JOIN products AS product ON product.tenant_id = binding.tenant_id
  AND product.id = binding.product_id AND product.archived_at IS NULL
WHERE project.tenant_id = :'tenant_id' AND project.id = :'project_id'
  AND project.state = 'registered' AND project.archived_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM connector_policy_realms AS other
      WHERE other.tenant_id = project.tenant_id AND other.project_id = project.id
        AND other.state = 'active')
ON CONFLICT DO NOTHING;
COMMIT;
SELECT json_build_object('id', id, 'revision', revision, 'descriptor_digest', descriptor_digest)
FROM connector_policy_realms WHERE tenant_id = :'tenant_id' AND project_id = :'project_id'
  AND id = :'realm_id' AND revision = 1 AND state = 'active'
  AND descriptor = '{encoded}'::jsonb AND source_policy_ref = '{source_ref}'
  AND evidence_policy_ref = '{evidence_ref}';
"""
    observed = read(config, statement)
    expected = {"id": config["realm_id"], "revision": 1, "descriptor_digest": digest}
    if not observed or json.loads(observed) != expected:
        raise ValueError("Product realm is missing or conflicts with the selected private policy")
    return expected


def register_ready(config, read=database, worker=registered_worker, *, timeout=0,
                   clock=time.monotonic, sleep=time.sleep):
    selected(config)
    if type(timeout) not in (int, float) or not 0 <= timeout <= 90:
        raise ValueError("selected registration wait must be at most 90 seconds")
    worker(config)
    deadline = clock() + timeout
    while True:
        raw = read(config, READ_READINESS)
        try:
            state = json.loads(raw)
        except (ValueError, TypeError):
            state = None
        if (not isinstance(state, dict) or set(state) !=
                {"project_state", "archived", "realm_active", "competing_cell"} or
                state["project_state"] not in ("pending", "registered") or
                type(state["archived"]) is not bool or type(state["realm_active"]) is not bool or
                type(state["competing_cell"]) is not bool or state["archived"] or state["competing_cell"]):
            raise ValueError("selected Project, Product binding or cell is foreign, retired or conflicting")
        if state["project_state"] == "registered" and state["realm_active"]:
            return register(config, read=read, worker=worker)
        remaining = deadline - clock()
        if remaining <= 0:
            raise ValueError("selected Project or realm setup timed out")
        sleep(min(1, remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register one existing Product cell under selected authority")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wait-seconds", type=int, default=0)
    parser.add_argument("--initialize-private-realm", action="store_true")
    args = parser.parse_args(argv)
    try:
        path = args.config.resolve()
        output_path = args.output.resolve()
        if (path.is_relative_to(ROOT) or path.stat().st_mode & 0o077 or
                output_path.is_relative_to(ROOT) or output_path.parent.stat().st_mode & 0o077 or
                output_path.exists()):
            raise ValueError("selected cell registration configuration must be private")
        config = json.loads(path.read_text())
        result = (initialize_private_realm(config) if args.initialize_private_realm else
                  register_ready(config, timeout=args.wait_seconds) if args.wait_seconds else register(config))
        with os.fdopen(os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"FAIL cell registration: {error if isinstance(error, ValueError) else 'selected setup unavailable'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
