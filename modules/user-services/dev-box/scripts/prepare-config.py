#!/usr/bin/env python3
"""Render explicit customer Dev Box inputs for the canonical module stage."""
import argparse
import ipaddress
import json
from pathlib import Path
import re


NAME = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}'
SUBNET = r'subnet-[0-9a-f]{8,17}'
SIZE = r'[a-z][a-z0-9-]*\.[a-z0-9]+'
RATE = r'[0-9]+(?:\.[0-9]{1,6})?'
FOUNDATION = {
    'deployment_id': NAME, 'policy_org_id': NAME, 'vpc_id': r'vpc-[0-9a-f]{8,17}',
    'private_subnet_id': SUBNET, 'gateway_security_group_id': r'sg-[0-9a-f]{8,17}',
    'gateway_execute_arn': r'arn:aws:execute-api:{region}:{account}:[a-z0-9]+/{env}',
    'run_table_arn': r'arn:aws:dynamodb:{region}:{account}:table/[A-Za-z0-9_.-]+',
    'crew_model_id': r'[A-Za-z0-9_.:-]{1,256}', 'instance_size': SIZE,
    'template_revision': NAME, 'workspace_disk_gb': int, 'max_disk_gb': int,
    'max_running_boxes': int, 'max_storage_gb': int,
    'max_running_hours': int, 'max_lease_minutes': int, 'idle_stop_minutes': int,
    'budget_usd': RATE, 'instance_hour_rate_usd': RATE,
    'disk_gb_hour_rate_usd': RATE, 'snapshot_gb_hour_rate_usd': RATE,
    'snapshot_retention_count': int, 'snapshot_max_gb_per_owner': int,
}
OPTIONAL_FOUNDATION = {
    'lease_mode': r'(?:fixed|inactivity)',
    'max_live_boxes': int,
    'dashboard_enabled': bool, 'private_subnet_ids': [SUBNET],
    'allowed_sizes': [SIZE], 'fallback_sizes': [SIZE], 'instance_hour_rates_usd': {SIZE: RATE},
    'rds_resource_id': r'db-[A-Z0-9]+', 'rds_username': r'[A-Za-z][A-Za-z0-9_]{0,62}',
    'snapshot_schedule': r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',
}
FOUNDATION_DEFAULTS = {'max_live_boxes': 100}
PLATFORM = {
    'vpc_id': r'vpc-[0-9a-f]{8,17}', 'vpc_cidr_block': 'cidr',
    'endpoint_subnet_ids': [SUBNET], 'build_subnet_id': SUBNET,
    'create_ssm_endpoints': bool,
}
OPTIONAL_PLATFORM = {'existing_ssm_endpoint_security_group_id': r'sg-[0-9a-f]{8,17}'}


def valid(value, rule):
    if rule is int:
        return type(value) is int and value >= 0
    if rule is bool:
        return type(value) is bool
    if isinstance(rule, list):
        return (type(value) is list and len(value) > 0
                and all(valid(item, rule[0]) for item in value)
                and len(value) == len(set(value)))
    if isinstance(rule, dict):
        key_rule, value_rule = next(iter(rule.items()))
        return type(value) is dict and all(valid(k, key_rule) and valid(v, value_rule) for k, v in value.items())
    if rule == 'cidr':
        try:
            return type(value) is str and ipaddress.ip_network(value).version == 4
        except ValueError:
            return False
    return type(value) is str and re.fullmatch(rule, value) is not None


def validate(config, account, environment, region):
    if not re.fullmatch(r'[0-9]{12}', account) or environment not in ('dev', 'staging', 'prod'):
        raise ValueError('Invalid target account or environment')
    if not re.fullmatch(r'[a-z]{2}(?:-[a-z]+)+-[0-9]+', region):
        raise ValueError('Invalid target region')
    if type(config) is not dict or set(config) != {'account_id', 'environment', 'region', 'foundation', 'platform'}:
        raise ValueError('Config requires only account_id, environment, region, foundation and platform')
    if (config['account_id'], config['environment'], config['region']) != (account, environment, region):
        raise ValueError('Dev Box config target differs from the active AWS account/environment/region')
    for group, required, optional in [('foundation', FOUNDATION, OPTIONAL_FOUNDATION), ('platform', PLATFORM, OPTIONAL_PLATFORM)]:
        values = config[group]
        if type(values) is not dict or set(required) - set(values) or set(values) - (set(required) | set(optional)):
            raise ValueError(f'{group} contains missing or unknown inputs; see dev-box-setup.md')
        for key, value in values.items():
            rule = {**required, **optional}[key]
            if isinstance(rule, str):
                rule = rule.replace('{account}', account).replace('{region}', re.escape(region)).replace('{env}', environment)
            if not valid(value, rule):
                raise ValueError(f'Invalid Dev Box {group}.{key}')
    foundation = {**FOUNDATION_DEFAULTS, **config['foundation']}
    platform = config['platform']
    if foundation['vpc_id'] != platform['vpc_id']:
        raise ValueError('Foundation and platform must use the same VPC')
    subnets = {foundation['private_subnet_id'], *foundation.get('private_subnet_ids', []), platform['build_subnet_id']}
    if not subnets <= set(platform['endpoint_subnet_ids']):
        raise ValueError('Guest and builder subnets must be covered by endpoint_subnet_ids')
    if platform['create_ssm_endpoints'] == ('existing_ssm_endpoint_security_group_id' in platform):
        raise ValueError('Supply existing_ssm_endpoint_security_group_id only when create_ssm_endpoints=false')
    allowed = foundation.get('allowed_sizes', [foundation['instance_size']])
    fallback = foundation.get('fallback_sizes', allowed)
    if foundation['instance_size'] not in allowed or not set(fallback) <= set(allowed):
        raise ValueError('Preferred and fallback instance sizes must be admitted by allowed_sizes')
    rates = foundation.get('instance_hour_rates_usd', {})
    if set(allowed) - {foundation['instance_size']} - set(rates) or set(rates) - set(allowed):
        raise ValueError('Supply an explicit instance_hour_rates_usd rate for each additional admitted size')
    if foundation['instance_size'] in rates and rates[foundation['instance_size']] != foundation['instance_hour_rate_usd']:
        raise ValueError('Preferred instance rate differs from instance_hour_rate_usd')
    if (foundation['workspace_disk_gb'] < 1 or foundation['max_disk_gb'] < foundation['workspace_disk_gb']
            or foundation['max_running_boxes'] > foundation['max_live_boxes']
            or foundation['snapshot_retention_count'] not in range(1, 1001)
            or foundation['snapshot_max_gb_per_owner'] < 1):
        raise ValueError('Dev Box disk, snapshot or running limits are inconsistent')
    return {
        # Bootstrap mode is omitted deliberately: the stage retains the live
        # SSM selection, and defaults to image only when no mode is published.
        'dev-box': {**foundation, 'account_id': account, 'environment': environment, 'region': region,
                    'stage_enabled': True},
        'dev-box-platform': {**platform, 'image_builder_enabled': True},
    }


def prepare(root, config, account, environment, region):
    rendered = validate(config, account, environment, region)
    destination = Path(root).resolve() / 'environments' / environment / 'modules'
    targets = {destination / f'{module}.tfvars': values for module, values in rendered.items()}
    for target in targets:
        if target.with_suffix('.tfvars.json').exists() or target.is_symlink():
            raise ValueError(f'Ambiguous Dev Box configuration: {target.name}')
    destination.mkdir(parents=True, exist_ok=True)
    # Validate both complete modules before replacing either. Keep the initial
    # source inputs privately; never copy development state/backend bindings.
    archive = Path(root).resolve() / '.adp-dev-box' / environment / 'original-config'
    archive.mkdir(parents=True, mode=0o700, exist_ok=True)
    for target, values in targets.items():
        backup = archive / target.name
        if target.exists() and not backup.exists():
            backup.write_bytes(target.read_bytes())
            backup.chmod(0o600)
        temporary = target.with_suffix('.tfvars.tmp')
        temporary.write_text('# Rendered from explicit --dev-box-config inputs.\n' + ''.join(
            f'{key} = {json.dumps(value, sort_keys=True)}\n' for key, value in sorted(values.items())))
        temporary.chmod(0o600)
        temporary.replace(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('root', 'config', 'account-id', 'env', 'region'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        prepare(args.root, json.loads(Path(args.config).expanduser().read_text()), args.account_id, args.env, args.region)
    except (ValueError, OSError) as error:
        parser.exit(2, f'Dev Box configuration: {error}\n')
    print('Prepared target-bound Dev Box inputs; canonical module states and installer are unchanged.')


if __name__ == '__main__':
    main()
