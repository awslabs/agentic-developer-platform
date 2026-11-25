#!/usr/bin/env python3
"""Reconcile only canonical App container ownership; never read or change credentials."""
import argparse
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

import boto3
from botocore.exceptions import ClientError

from worker_marker import private_write

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / 'modules/agent-factory/webhook-ingress/infra'
ADDRESSES = {'aws_secretsmanager_secret.github_app_id': 'id',
             'aws_secretsmanager_secret.github_app_key': 'key'}


class PulledState(dict):
    def __init__(self, document):
        super().__init__(json.loads(document))
        # Typed import variables can accept exact decimal strings. Keep them
        # separately so preserving outputs cannot round a Terraform number
        # through Python's binary float representation. State comparisons and
        # serialized evidence continue to use only the original mapping.
        self.import_outputs = json.loads(document, parse_float=str).get('outputs', {})


def state_outputs(state):
    return getattr(state, 'import_outputs', (state or {}).get('outputs', {}))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(args, directory):
    result = subprocess.run(args, cwd=MODULE, text=True, capture_output=True)
    if result.returncode:
        # Terraform diagnostics can include unrelated state. Retain them privately.
        log = Path(directory) / ('failure-' + uuid.uuid4().hex + '.log')
        private_write(log, result.stdout + result.stderr)
        raise RuntimeError(f'{args[0]} {args[1]} failed; private diagnostic: {log}')
    return result.stdout


def backend(account, region, environment):
    path = Path(os.environ.get('TF_DATA_DIR', MODULE / '.terraform')) / 'terraform.tfstate'
    data = json.loads(path.read_text()).get('backend', {})
    config = data.get('config', {})
    state_region = os.environ.get('ADP_STATE_REGION') or region
    require(re.fullmatch(r'[a-z]{2}(?:-[a-z]+)+-[0-9]+', state_region), 'Invalid App state region')
    expected = {'bucket': f'adp-terraform-state-{account}',
                'key': f'{environment}/modules/webhook-ingress/terraform.tfstate', 'region': state_region}
    require(data.get('type') == 's3' and all(config.get(k) == v for k, v in expected.items())
            and config.get('workspace_key_prefix', 'env:') in ('env:', None),
            'App reconciliation requires the original canonical webhook backend')
    return expected


def owned(state, address):
    rows = [r for r in (state or {}).get('resources', [])
            if r.get('mode') == 'managed' and not r.get('module')
            and r.get('type') + '.' + r.get('name') == address]
    require(len(rows) <= 1, 'Ambiguous App container state ownership')
    if not rows:
        return None
    instances = rows[0].get('instances', [])
    require(len(instances) == 1 and not instances[0].get('deposed') and 'index_key' not in instances[0],
            'Ambiguous App container state instance')
    return instances[0]['attributes']


def describe(client, identity):
    try:
        data = client.describe_secret(SecretId=identity)
    except ClientError as error:
        if error.response['Error']['Code'] == 'ResourceNotFoundException':
            return None
        raise ValueError('Cannot verify App container metadata: ' + error.response['Error']['Code']) from None
    result = {k: data.get(k) for k in ('ARN', 'Name', 'DeletedDate', 'KmsKeyId')}
    result['Tags'] = sorted(data.get('Tags', []), key=lambda tag: (tag['Key'], tag['Value']))
    result['VersionIdsToStages'] = {k: sorted(v) for k, v in data.get('VersionIdsToStages', {}).items()}
    return result


def validate_live(data, name, account, region, *, adopt=False):
    require(data and data.get('Name') == name and not data.get('DeletedDate')
            and re.fullmatch(rf'arn:aws:secretsmanager:{re.escape(region)}:{account}:secret:{re.escape(name)}-[A-Za-z0-9]{{6}}', data.get('ARN', '')),
            'App container identity or deletion status is invalid')
    if adopt:
        tags = {t['Key']: t['Value'] for t in data.get('Tags') or []}
        ui = tags.get('ManagedBy') == 'adp-gateway-register' and bool(re.fullmatch('[a-z0-9-]+', tags.get('AppSlug', '')))
        terraform = tags.get('ManagedBy') == 'terraform' and tags.get('Project') == 'adp' and tags.get('Module') == 'webhook-ingress'
        require(ui or terraform, 'Unowned App container lacks canonical registration or Terraform provenance')
        if ui:
            versions = data.get('VersionIdsToStages') or {}
            require(sum('AWSCURRENT' in stages for stages in versions.values()) == 1,
                    'Registered App container has no unique current credential version')
    return data


def pull(s3, binding, directory):
    try:
        s3.head_object(Bucket=binding['bucket'], Key=binding['key'])
    except ClientError as error:
        if error.response['Error']['Code'] in ('404', 'NoSuchKey', 'NotFound'):
            return None
        raise ValueError('Cannot verify original App state backend: ' + error.response['Error']['Code']) from None
    state = PulledState(command(['terraform', 'state', 'pull'], directory))
    require(state.get('lineage') and type(state.get('serial')) is int, 'Original App state has no lineage/serial')
    return state


def comparison_state(state):
    """Terraform serializes its check-result maps in an unspecified order.

    Only these two map-backed collections are unordered. Keep all their fields
    and entries, and preserve resource order and every other list verbatim.
    """
    result = copy.deepcopy(state)
    if result is None:
        return result
    require(isinstance(result, dict), 'Original App state is not an object')
    checks = result.get('check_results')
    if checks is not None:
        require(isinstance(checks, list) and all(isinstance(check, dict) for check in checks),
                'Original App state has invalid check results')
        for check in checks:
            objects = check.get('objects')
            if objects is not None:
                require(isinstance(objects, list) and all(isinstance(obj, dict) for obj in objects),
                        'Original App state has invalid check objects')
                objects.sort(key=lambda obj: json.dumps(obj, sort_keys=True))
        checks.sort(key=lambda check: json.dumps(check, sort_keys=True))
    return result


def same_state(expected, actual, *, receipt=None):
    before, after = comparison_state(expected), comparison_state(actual)
    before_json, after_json = (json.dumps(state, sort_keys=True) for state in (before, after))
    if before_json != after_json and receipt is not None:
        # Retain a useful diagnosis without copying state values into the receipt.
        receipt['state_comparison_failure'] = {
            'changed_top_level_fields': sorted(
                key for key in set(before or {}) | set(after or {})
                if key not in (before or {}) or key not in (after or {})
                or json.dumps(before[key], sort_keys=True) != json.dumps(after[key], sort_keys=True)),
            'expected_comparison_sha256': hashlib.sha256(before_json.encode()).hexdigest(),
            'actual_comparison_sha256': hashlib.sha256(after_json.encode()).hexdigest(),
            'expected_serial': (before or {}).get('serial'),
            'actual_serial': (after or {}).get('serial'),
        }
    require(before_json == after_json,
            'Original Terraform state changed during App reconciliation; retry from fresh ownership')


def unique_owner(state, address, arn):
    for row in (state or {}).get('resources', []):
        if row.get('mode') != 'managed' or row.get('type') != 'aws_secretsmanager_secret':
            continue
        if not row.get('module') and row['type'] + '.' + row['name'] == address:
            continue
        require(not any(arn in (item.get('attributes', {}).get('id'), item.get('attributes', {}).get('arn'))
                        for item in row.get('instances', [])), 'App container is already owned at another Terraform address')


def state_transition(before, after, address):
    require(after and (not before or before['lineage'] == after['lineage']), 'App reconciliation changed original state lineage')
    def retained(state):
        return sorted(json.dumps(r, sort_keys=True) for r in (state or {}).get('resources', [])
                      if r.get('mode') == 'managed' and (r.get('module') or r['type'] + '.' + r['name'] != address))
    require(retained(before) == retained(after), 'App reconciliation changed another managed state resource')
    require(json.dumps(state_outputs(before), sort_keys=True) == json.dumps(state_outputs(after), sort_keys=True),
            'App reconciliation changed original state outputs')


def import_arguments(args):
    # A deployment may pass its ordered var files/values, never another state or backend.
    index = 0
    while index < len(args):
        value = args[index]
        if value in ('-var', '-var-file'):
            require(index + 1 < len(args), 'Missing App import variable value')
            index += 2
        else:
            require(value.startswith(('-var=', '-var-file=')), 'Unexpected App import argument')
            index += 1
    return args


def terraform_type(value):
    """Render a persisted cty type without inferring types from JSON values."""
    if isinstance(value, str) and value in ('string', 'number', 'bool', 'dynamic'):
        return 'any' if value == 'dynamic' else value
    require(isinstance(value, list) and len(value) == 2, 'Invalid retained App output type')
    kind, members = value
    if kind in ('list', 'set', 'map'):
        return f'{kind}({terraform_type(members)})'
    if kind == 'tuple' and isinstance(members, list):
        return 'tuple([' + ','.join(terraform_type(member) for member in members) + '])'
    if kind == 'object' and isinstance(members, dict):
        require(all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', key) for key in members),
                'Retained App output has an unsupported object attribute name')
        return 'object({' + ','.join(
            key + ':' + terraform_type(member)
            for key, member in members.items()) + '})'
    raise ValueError('Invalid retained App output type')


def import_configuration(address, name, account, region, directory, state):
    """Keep import from walking unrelated module resources and lifecycle edges.

    Terraform's full-config import can persist empty resource records and force
    create_before_destroy on existing dependencies, even without refreshing
    them. Use only the selected container's literal identity. The command still
    runs in MODULE, with its initialized backend, dependency lock and providers;
    do not initialize another backend or pass deployment variables to this
    deliberately independent configuration.
    """
    require(address in ADDRESSES, 'Unexpected App import address')
    config = Path(directory).resolve() / ('import-' + uuid.uuid4().hex)
    config.mkdir(mode=0o700)
    path = config / 'main.tf.json'
    definition = {
        'terraform': {'backend': {'s3': {}}, 'required_providers': {'aws': {'source': 'hashicorp/aws'}}},
        'provider': {'aws': {'region': region, 'allowed_account_ids': [account]}},
        'resource': {'aws_secretsmanager_secret': {address.split('.')[1]: {'name': name}}},
    }
    values = {}
    outputs = state_outputs(state)
    for index, (output_name, output) in enumerate(outputs.items()):
        require(output['value'] is not None, 'Cannot preserve a null root output during App import')
        variable = f'adp_reconciliation_output_{index}'
        sensitive = output.get('sensitive', False)
        definition.setdefault('variable', {})[variable] = {'type': terraform_type(output['type']), 'sensitive': sensitive}
        definition.setdefault('output', {})[output_name] = {'value': '${var.' + variable + '}', 'sensitive': sensitive}
        values[variable] = output['value']
    private_write(path, json.dumps(definition, indent=2) + '\n')
    variable_path = config / 'outputs.tfvars.json'
    private_write(variable_path, json.dumps(values, indent=2, allow_nan=False) + '\n')
    return path, variable_path


def reconcile(account, region, environment, directory, variables):
    require(re.fullmatch('[0-9]{12}', account) and re.fullmatch('[a-z][a-z0-9-]*', environment)
            and re.fullmatch(r'[a-z]{2}(?:-[a-z]+)+-[0-9]+', region), 'Invalid App reconciliation target')
    # Retain the caller's argument validation. Its variables belong to the
    # subsequent full module plan, not to the literal App-only import below.
    import_arguments(variables)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0, 'App reconciliation evidence directory must be private')
    require(boto3.client('sts', region_name=region).get_caller_identity()['Account'] == account,
            'App reconciliation AWS account mismatch')
    binding = backend(account, region, environment)
    require(command(['terraform', 'workspace', 'show'], directory).strip() == 'default', 'App reconciliation requires the original default workspace')
    secrets = boto3.client('secretsmanager', region_name=region)
    s3 = boto3.client('s3', region_name=binding['region'])
    state = pull(s3, binding, directory)
    receipt = {'schema': 1, 'account': account, 'region': region, 'environment': environment,
               'backend': binding, 'source_sha': command(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], directory).strip(),
               'status': 'checking', 'operations': [], 'secret_values_read': False, 'aws_mutations': False}
    run_id = uuid.uuid4().hex
    receipt_path = directory / f'reconciliation-{run_id}.json'

    def save():
        receipt['updated_utc'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        private_write(receipt_path, json.dumps(receipt, indent=2, default=str) + '\n')

    save()
    try:
        decisions = []
        for address, suffix in ADDRESSES.items():
            name = f'adp/{environment}/github-app/adp-agent-platform-{suffix}'
            previous = owned(state, address)
            current = describe(secrets, name)
            if current:
                unique_owner(state, address, current['ARN'])
            if previous:
                require(previous.get('name') == name and previous.get('id') == previous.get('arn'), 'Original App resource identity differs from canonical name')
                validate_live({'Name': name, 'ARN': previous['arn']}, name, account, region)
                old = describe(secrets, previous['arn'])
                if old:
                    validate_live(old, name, account, region)
                    require(current and current['ARN'] == old['ARN'], 'Original App ARN is still live and differs from selected container')
                    decisions.append((address, name, previous, current, 'unchanged'))
                    continue
                require(current is not None, 'Previously owned App container is absent; recovery cannot recreate credentials')
            if current:
                validate_live(current, name, account, region, adopt=True)
            decisions.append((address, name, previous, current, 'rebind' if previous else 'import' if current else 'fresh'))
        slugs = {t['Value'] for _, _, _, live, _ in decisions if live for t in live.get('Tags') or [] if t['Key'] == 'AppSlug'}
        require(len(slugs) <= 1, 'App container pair belongs to different registrations')
        receipt['retained_metadata_before'] = {address: live for address, _, _, live, _ in decisions}
        save()
        for address, name, previous, current, action in decisions:
            entry = {'address': address, 'action': action, 'before_arn': previous.get('arn') if previous else None,
                     'current_metadata': current, 'status': 'verified'}
            receipt['operations'].append(entry)
            save()
            if action in ('unchanged', 'fresh'):
                continue
            require(describe(secrets, name) == current, 'App container metadata changed before ownership transition')
            if previous:
                require(describe(secrets, previous['arn']) is None, 'Old App ARN reappeared before state reconciliation')
            same_state(state, pull(s3, binding, directory), receipt=receipt)
            config, output_vars = import_configuration(address, name, account, region, directory, state)
            entry.update(import_config=str(config), import_config_sha256=hashlib.sha256(config.read_bytes()).hexdigest(),
                         import_output_vars=str(output_vars), import_output_vars_sha256=hashlib.sha256(output_vars.read_bytes()).hexdigest())
            backup = directory / f'before-{run_id}-{ADDRESSES[address]}.tfstate'
            private_write(backup, json.dumps(state, indent=2) + '\n')
            entry.update(backup=str(backup), backup_sha256=hashlib.sha256(backup.read_bytes()).hexdigest(), status='backed_up')
            save()
            if action == 'rebind':
                command(['terraform', 'state', 'rm', '-lock-timeout=60s', address], directory)
                refreshed = pull(s3, binding, directory)
                state_transition(state, refreshed, address)
                state = refreshed
                require(owned(state, address) is None, 'Stale App address was not removed from original state')
                entry['status'] = 'removed_absent_arn'
                save()
            # Imports are idempotently rediscovered after any uncertain response.
            require(describe(secrets, name) == current, 'App container changed before import')
            same_state(state, pull(s3, binding, directory), receipt=receipt)
            command(['terraform', 'import', '-input=false', '-lock-timeout=60s',
                     '-config=' + str(config.parent), '-var-file=' + str(output_vars), address, current['ARN']], directory)
            entry['status'] = 'import_returned'
            save()
            refreshed = pull(s3, binding, directory)
            state_transition(state, refreshed, address)
            state = refreshed
            actual = owned(state, address)
            require(actual and actual.get('id') == actual.get('arn') == current['ARN'] and actual.get('name') == name,
                    'Canonical App import did not retain the selected identity')
            require(describe(secrets, name) == current, 'App metadata changed during state-only reconciliation')
            entry['status'] = 'imported_verified'
            save()
        receipt['retained_metadata_after'] = {address: describe(secrets, name) for address, name, _, _, _ in decisions}
        save()
        require(receipt['retained_metadata_before'] == receipt['retained_metadata_after'],
                'App container pair metadata changed during ownership reconciliation')
        receipt.update(status='verified', state_lineage=(state or {}).get('lineage'), state_serial=(state or {}).get('serial'))
        save()
        print(f'App container ownership verified; state-only evidence: {receipt_path}')
        return receipt
    except Exception:
        receipt['status'] = 'incomplete'
        save()
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('account', 'region', 'environment', 'directory'):
        parser.add_argument('--' + option, required=True)
    parser.add_argument('--import-arg', action='append', default=[])
    args = parser.parse_args()
    try:
        reconcile(args.account, args.region, args.environment, args.directory, args.import_arg)
    except (ValueError, OSError, RuntimeError, ClientError) as error:
        raise SystemExit('App container ownership reconciliation incomplete: ' + str(error))
