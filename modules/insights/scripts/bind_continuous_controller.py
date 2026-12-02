"""Bind an existing registered service to one cell through its operator identity.

This is a compare-and-set on cell routing, not a collector or source grant. The
current collector, database roles, realm and Product must already be registered.
"""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'poc/devlake'))
import cell_registry as registry


def bind(config, controller_id, controller_role_arn, expected_revision, *, read=registry.database, worker=registry.registered_worker):
    registry.selected(config)
    if (not isinstance(controller_id, str) or not registry.ID.fullmatch(controller_id)
            or controller_id == config['consumer']
            or not isinstance(controller_role_arn, str) or not re.fullmatch(
                rf"arn:aws:iam::{config['account']}:role/[A-Za-z0-9_+=,.@/-]+", controller_role_arn)
            or type(expected_revision) is not int or expected_revision < 1):
        raise ValueError('An exact separate controller identity and current routing revision are required')
    worker(config)
    worker({**config, 'consumer': controller_id, 'role_arn': controller_role_arn})
    if read(config, registry.ROLES) != '3':
        raise ValueError('Three independent IAM-only database users are required')
    current = json.loads(read(config, registry.READ_CELL))
    expected = {key: config[key] for key in ('tenant_id', 'project_id', 'cell_id', 'realm_id',
        'realm_revision', 'database_ref', 'role_ref', 'object_prefix', 'consumer', 'audience')}
    expected.update(state='active', routing_revision=expected_revision)
    if current != expected:
        raise ValueError('Current cell identity or routing revision differs')
    # Identifiers above reject quotes and SQL metacharacters. Existing scoped
    # Product/realm read is repeated inside this one transaction before mutation.
    eligible = registry.READ_CELL.strip().removesuffix(';')
    statement = f"""
BEGIN;
WITH eligible AS ({eligible})
UPDATE connector_cells AS cell
SET insights_controller_id = '{controller_id}', routing_revision = routing_revision + 1
WHERE cell.tenant_id = :'tenant_id' AND cell.project_id = :'project_id' AND cell.id = :'cell_id'
  AND cell.state = 'active' AND cell.workload_id = :'consumer'
  AND cell.database_ref = :'database_ref' AND cell.role_ref = :'role_ref'
  AND cell.object_prefix = :'object_prefix' AND cell.audience = :'audience'
  AND cell.realm_id = :'realm_id' AND cell.realm_revision = :'realm_revision'::bigint
  AND cell.routing_revision = {expected_revision}
  AND EXISTS (SELECT 1 FROM eligible)
RETURNING json_build_object('cell_id', cell.id, 'controller_id', cell.insights_controller_id,
                            'collector_id', cell.workload_id, 'routing_revision', cell.routing_revision);
COMMIT;
"""
    result = read(config, statement)
    receipt = {'cell_id': config['cell_id'], 'controller_id': controller_id,
               'collector_id': config['consumer'], 'routing_revision': expected_revision + 1}
    if not result or json.loads(result) != receipt:
        raise ValueError('Cell binding conflicted; reread authority before retrying')
    worker(config)
    worker({**config, 'consumer': controller_id, 'role_arn': controller_role_arn})
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--controller-id', required=True)
    parser.add_argument('--controller-role-arn', required=True)
    parser.add_argument('--expected-routing-revision', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    config_path, output = args.config.resolve(), args.output.resolve()
    if (config_path.is_relative_to(registry.ROOT) or config_path.stat().st_mode & 0o077
            or output.is_relative_to(registry.ROOT) or output.parent.stat().st_mode & 0o077 or output.exists()):
        raise ValueError('Use private external configuration and a new private output path')
    result = bind(json.loads(config_path.read_text()), args.controller_id, args.controller_role_arn, args.expected_routing_revision)
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        json.dump(result, stream, sort_keys=True)
        stream.write('\n')


if __name__ == '__main__':
    main()
