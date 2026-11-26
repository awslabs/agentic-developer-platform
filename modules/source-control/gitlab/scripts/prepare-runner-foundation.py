#!/usr/bin/env python3
"""Prepare private, target-bound runner foundation plans without applying them."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

ROOT = Path(__file__).resolve().parents[4]
RUNNERS = ROOT / 'modules/source-control/gitlab/runners'
STAGES = {
    'builder': ('builder/infra', 'gitlab-runner-build'),
    'ca-exporter': ('ca-exporter/infra', 'gitlab-runner-ca-exporter'),
    'image-builder': ('image/infra', 'gitlab-runner-image-builder'),
    'tls': ('tls/infra', 'gitlab-runner-tls'),
}
BASE_KEYS = {'schema_version', 'account_id', 'region', 'environment', 'aws_profile',
             'operator_role_arn', 'source_revision'}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def private_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    path.chmod(0o600)


def validate(config, stage):
    optional = {'trusted_operator_role_arns'} if stage == 'ca-exporter' else (
        {'builder_network'} if stage == 'image-builder' else (
            {'private_zone_name', 'gitlab_domain'} if stage == 'tls' else set()))
    require(isinstance(config, dict) and BASE_KEYS <= set(config) <= BASE_KEYS | optional
            and type(config['schema_version']) is int and config['schema_version'] == 1,
            'Unsupported foundation configuration')
    require(re.fullmatch(r'[0-9]{12}', config['account_id'])
            and re.fullmatch(r'[a-z]{2}(-[a-z]+)+-[0-9]+', config['region'])
            and config['environment'] == 'dev', 'The existing runner foundations support an exact dev target')
    require(isinstance(config['aws_profile'], str) and re.fullmatch(r'[A-Za-z0-9_+=,.@/-]+', config['aws_profile']),
            'An explicit named AWS profile is required')
    account = config['account_id']
    role = rf'arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+'
    require(re.fullmatch(role, config['operator_role_arn']) and re.fullmatch(r'[0-9a-f]{40}', config['source_revision']),
            'An exact operator role and source revision are required')
    variables = {'account_id': account, 'aws_region': config['region']}
    if stage == 'tls':
        zone, domain = config.get('private_zone_name'), config.get('gitlab_domain')
        require(isinstance(zone, str) and isinstance(domain, str)
                and re.fullmatch(r'[a-z0-9.-]+', zone) and re.fullmatch(r'[a-z0-9.-]+', domain)
                and domain.endswith('.' + zone), 'TLS requires the retained private zone and its exact GitLab hostname')
        variables.update(environment='dev', private_zone_name=zone, gitlab_domain=domain)
    if stage == 'ca-exporter':
        trust = config.get('trusted_operator_role_arns')
        require(isinstance(trust, list) and trust and len(trust) == len(set(trust))
                and all(isinstance(arn, str) and re.fullmatch(role, arn)
                        and arn != f'arn:aws:iam::{account}:role/adp-dev-gitlab-runner-ca-exporter' for arn in trust),
                'CA exporter trust requires exact existing roles, separate from its own identity')
        variables.update(environment='dev', trusted_operator_role_arns=trust)
    if stage == 'image-builder' and 'builder_network' in config:
        network = config['builder_network']
        require(isinstance(network, dict) and {'vpc_id', 'interface_endpoint_ids'} <= set(network)
                <= {'vpc_id', 'interface_endpoint_ids', 'private_ssm_subnet_id', 'standalone_ingress_group_ids'},
                'Builder network requires a VPC and exact interface endpoints')
        endpoints = network['interface_endpoint_ids']
        subnet = network.get('private_ssm_subnet_id')
        ingress = network.get('standalone_ingress_group_ids', [])
        require(re.fullmatch(r'vpc-[0-9a-f]{8,17}', network['vpc_id'])
                and (subnet is None or re.fullmatch(r'subnet-[0-9a-f]{8,17}', subnet))
                and isinstance(endpoints, list) and (4 if subnet is None else 2) <= len(endpoints) <= 5
                and len(endpoints) == len(set(endpoints))
                and all(re.fullmatch(r'vpce-[0-9a-f]{8,17}', value) for value in endpoints), 'Invalid builder network')
        require(isinstance(ingress, list) and len(ingress) == len(set(ingress))
                and all(isinstance(group, str) and re.fullmatch(r'sg-[0-9a-f]{8,17}', group) for group in ingress),
                'Bind only exact endpoint groups whose source owner supports standalone ingress')
        variables['builder_network'] = network
    return variables


def environment(config, directory):
    # Explicit profiles must not be shadowed by inherited static/web-identity credentials.
    removed = {'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_SECURITY_TOKEN',
               'AWS_ROLE_ARN', 'AWS_WEB_IDENTITY_TOKEN_FILE'}
    env = {k: v for k, v in os.environ.items() if k not in removed and not k.startswith(('TF_CLI_ARGS', 'TF_VAR_'))}
    env.update(AWS_PROFILE=config['aws_profile'], AWS_DEFAULT_PROFILE=config['aws_profile'], AWS_REGION=config['region'],
               AWS_DEFAULT_REGION=config['region'], TF_DATA_DIR=str(directory / 'terraform-data'),
               TF_WORKSPACE='default', TF_IN_AUTOMATION='true')
    return env


def execute(args, env, log, allowed=(0,)):
    result = subprocess.run(args, env=env, capture_output=True, timeout=1800, check=False)
    log.write_bytes(result.stdout + result.stderr)
    log.chmod(0o600)
    require(result.returncode in allowed, f'{args[0]} failed; inspect the private {log.name}')
    return result


def execution_sources(revision, paths, *, root=ROOT):
    """Bind only executable inputs; portable environment generation stays outside them."""
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'Source revision must be immutable')
    selected = [str(Path(path).relative_to(root)) for path in paths]
    raw = subprocess.run(['git', '-C', str(root), 'ls-tree', '-r', '-z', revision, '--', *selected],
                         capture_output=True, check=True).stdout
    manifest = {}
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        metadata, name = entry.split(b'\t', 1)
        mode, kind, oid = metadata.split()
        require(mode in (b'100644', b'100755') and kind == b'blob', 'Unsupported executable source entry')
        relative = name.decode()
        path = root / relative
        require(path.is_file() and not path.is_symlink(), 'Source file is missing or replaced by a symlink')
        value = path.read_bytes()
        # Compare the committed bytes directly; a Git object ID alone is not
        # a security digest for the executable source we are about to use.
        committed = subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', oid.decode()],
                                   capture_output=True, check=True).stdout
        require(value == committed, 'Executable source differs from selected commit')
        manifest[relative] = hashlib.sha256(value).hexdigest()
    require(manifest, 'Selected executable source is absent from the commit')
    for selected_path in paths:
        selected_path = Path(selected_path)
        for directory, dirs, files in os.walk(selected_path) if selected_path.is_dir() else [(selected_path.parent, [], [selected_path.name])]:
            # These local caches are never copied or archived as source, and the
            # Terraform commands use their separate private TF_DATA_DIR.
            cache = Path(directory) / '__pycache__'
            if '__pycache__' in dirs:
                require(not cache.is_symlink() and all(p.is_file() and not p.is_symlink()
                    and re.fullmatch(r'.+\.cpython-[0-9]+(?:\.opt-[0-9]+|-pytest-[0-9]+(?:\.[0-9]+)*)?\.pyc', p.name)
                    and str((Path(directory) / (p.name.split('.')[0] + '.py')).relative_to(root)) in manifest
                    for p in cache.iterdir()), 'Untracked code in Python cache directory')
            dirs[:] = [name for name in dirs if name not in ('.terraform', '__pycache__')]
            require(not any((Path(directory) / name).is_symlink() for name in dirs), 'Untracked source directory symlink')
            for name in files:
                path = Path(directory) / name
                if name == '.terraform.lock.hcl' and str(path.relative_to(root)) not in manifest:
                    continue  # Generated dependency metadata; copied only when tracked.
                require(str(path.relative_to(root)) in manifest and not path.is_symlink(), 'Untracked file in executable source')
    return manifest


def expected_resources(stage, variables):
    if stage == 'tls':
        return {'tls_private_key.ca', 'tls_self_signed_cert.ca', 'tls_private_key.endpoint',
                'tls_cert_request.endpoint', 'tls_locally_signed_cert.endpoint', 'aws_acm_certificate.endpoint'}
    if stage == 'builder':
        return {'aws_iam_role.builder', 'aws_iam_role_policy.builder', 'aws_codebuild_project.builder'} | {
            f'aws_ecr_repository.runtime["{name}"]' for name in ('bootstrap', 'helper', 'job')}
    if stage == 'ca-exporter':
        return {'aws_iam_role.runner_ca_exporter'}
    return {'aws_iam_role.image_builder', 'aws_iam_instance_profile.image_builder', 'aws_iam_role_policy.image_builder'} | (
        {'aws_security_group.image_builder[0]'} if variables.get('builder_network') is not None else set()) | (
        {'aws_security_group.builder_ssm[0]', 'aws_vpc_security_group_ingress_rule.builder_managed_ssm[0]',
         'aws_vpc_endpoint.builder_ssm["ssm"]', 'aws_vpc_endpoint.builder_ssm["ssmmessages"]'}
        if (variables.get('builder_network') or {}).get('private_ssm_subnet_id') else set())


def endpoint_ingress_addresses(plan, variables):
    """Derive allowed rule destinations from the exact endpoint data in the plan."""
    network = variables.get('builder_network')
    if network is None:
        return set()
    rows = {}
    for container in (plan.get('prior_state', {}).get('values', {}), plan.get('planned_values', {})):
        rows.update({r['address']: r['values'] for r in container.get('root_module', {}).get('resources', []) if r.get('mode') == 'data'})
    rows.update({r['address']: r['change']['after'] for r in plan.get('resource_changes', [])
                 if r.get('mode') == 'data' and r['change'].get('after') is not None})
    groups = set()
    for endpoint in network['interface_endpoint_ids']:
        attrs = rows.get(f'data.aws_vpc_endpoint.builder["{endpoint}"]', {})
        require(attrs.get('id') == endpoint and attrs.get('vpc_id') == network['vpc_id']
                and attrs.get('vpc_endpoint_type') == 'Interface' and attrs.get('state') == 'available'
                and attrs.get('private_dns_enabled') is True and attrs.get('security_group_ids'),
                'Existing endpoint ownership is not materialized in the full plan')
        groups.update(attrs['security_group_ids'])
    require(all(re.fullmatch(r'sg-[0-9a-f]{8,17}', group) for group in groups), 'Invalid endpoint security group')
    vpc = rows.get('data.aws_vpc.builder[0]', {})
    require(vpc.get('id') == network['vpc_id'] and isinstance(vpc.get('cidr_block'), str),
            'Existing VPC CIDR is not materialized in the full plan')
    needed = set()
    for group in groups:
        attrs = rows.get(f'data.aws_security_group.builder_endpoint["{group}"]', {})
        require(attrs.get('id') == group and attrs.get('vpc_id') == network['vpc_id']
                and attrs.get('arn') == f"arn:aws:ec2:{variables['aws_region']}:{variables['account_id']}:security-group/{group}",
                'Existing endpoint group ownership must be materialized')
        ids = rows.get(f'data.aws_vpc_security_group_rules.builder_endpoint["{group}"]', {}).get('ids')
        require(isinstance(ids, list), 'Existing endpoint rules must be materialized')
        rules = [rows.get(f'data.aws_vpc_security_group_rule.builder_endpoint["{rule_id}"]', {}) for rule_id in ids]
        require(all(rule.get('security_group_id') == group and isinstance(rule.get('is_egress'), bool) for rule in rules),
                'Existing endpoint rule ownership must be materialized')
        covered = any(not rule['is_egress'] and (rule['ip_protocol'] == '-1' or
                       (rule['ip_protocol'] == 'tcp' and rule['from_port'] <= 443 <= rule['to_port']))
                      and vpc['cidr_block'] == rule.get('cidr_ipv4') for rule in rules)
        if not covered:
            needed.add(group)
    reviewed = set(network.get('standalone_ingress_group_ids', []))
    require(needed <= reviewed <= groups,
            'Missing standalone-ingress owner binding; do not compete with retained inline rules')
    return {f'aws_vpc_security_group_ingress_rule.builder_existing_endpoint["{group}"]' for group in needed}


def check_plan(plan, stage, config, variables):
    require(plan.get('complete') is True and plan.get('errored') is False and not plan.get('deferred_changes'),
            'Foundation plan is incomplete')
    require(plan['variables']['account_id']['value'] == config['account_id']
            and plan['variables']['aws_region']['value'] == config['region'], 'Foundation plan target differs')
    managed = [r for r in plan.get('resource_changes', []) if r['mode'] == 'managed']
    expected = expected_resources(stage, variables)
    if stage == 'image-builder':
        expected |= endpoint_ingress_addresses(plan, variables)
    require({r['address'] for r in managed} == expected
            and len(managed) == len(expected), 'Foundation plan has unexpected ownership')
    require(all(r['change']['actions'] in (['create'], ['no-op']) for r in managed),
            'Foundation update or deletion requires a separate reviewed operation')
    creates = [r for r in managed if r['change']['actions'] == ['create']]
    for resource in managed:
        if resource['type'] == 'aws_vpc_endpoint':
            require(resource['change']['after'].get('private_dns_enabled') is False,
                    'Builder-only SSM endpoints must not alter retained VPC DNS')
        if resource['type'] == 'aws_vpc_security_group_ingress_rule':
            attrs = resource['change']['after']
            require(attrs['ip_protocol'] == 'tcp' and attrs['from_port'] == attrs['to_port'] == 443
                    and not any(attrs.get(key) for key in ('cidr_ipv4', 'cidr_ipv6', 'prefix_list_id')),
                    'Builder endpoint rule must allow only HTTPS from its exact source group')
            if 'builder_existing_endpoint[' in resource['address']:
                require(resource['address'].endswith('["' + attrs['security_group_id'] + '"]'), 'Endpoint rule destination differs')
            builder_group = next(r for r in managed if r['address'] == 'aws_security_group.image_builder[0]')
            require(attrs.get('referenced_security_group_id') == builder_group['change']['after'].get('id'),
                    'Endpoint rule source differs from the owned builder group')
            if attrs.get('referenced_security_group_id') is None:
                require(resource['change'].get('after_unknown', {}).get('referenced_security_group_id') is True
                        and builder_group['change'].get('after_unknown', {}).get('id') is True
                        and builder_group['change']['actions'] == ['create'], 'Unknown rule source is not bound to a new owned group')
            if resource['address'] == 'aws_vpc_security_group_ingress_rule.builder_managed_ssm[0]':
                destination = next(r for r in managed if r['address'] == 'aws_security_group.builder_ssm[0]')
                require(attrs.get('security_group_id') == destination['change']['after'].get('id'), 'Managed SSM rule destination differs')
                if attrs.get('security_group_id') is None:
                    require(resource['change'].get('after_unknown', {}).get('security_group_id') is True
                            and destination['change'].get('after_unknown', {}).get('id') is True,
                            'Unknown rule destination is not bound to the owned SSM group')
    require(not creates or plan.get('applyable') is True, 'Creation plan is not executable')
    if stage == 'builder' and len(creates) == 6:
        spec = importlib.util.spec_from_file_location('builder_guard', RUNNERS / 'builder/infra/check_plan.py')
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        guard.check(plan, config['account_id'], config['region'])
    return managed


def access_handoff(managed, config, stage):
    """Materialize exact source-plan IAM documents; never infer a wildcard grant."""
    account = config['account_id']
    roles, policies, profiles = [], [], []
    for resource in managed:
        values = resource['change']['after']
        row = {'address': resource['address'], 'actions': resource['change']['actions']}
        if resource['type'] == 'aws_iam_role':
            roles.append({**row, 'arn': f"arn:aws:iam::{account}:role/{values['name']}", 'name': values['name'],
                'trust': json.loads(values['assume_role_policy']), 'permissions_boundary': values.get('permissions_boundary'),
                'tags': values.get('tags_all') or values.get('tags') or {}})
        elif resource['type'] == 'aws_iam_role_policy':
            policies.append({**row, 'name': values['name'], 'document': json.loads(values['policy'])})
        elif resource['type'] == 'aws_iam_instance_profile':
            profiles.append({**row, 'arn': f"arn:aws:iam::{account}:instance-profile/{values['name']}", 'name': values['name'],
                             'tags': values.get('tags_all') or values.get('tags') or {}})
    require(len(roles) == (0 if stage == 'tls' else 1), 'Unexpected foundation IAM ownership')
    for policy in policies:
        policy['role_arn'] = roles[0]['arn']
    for profile in profiles:
        profile['role_arn'] = roles[0]['arn']
    operations = []
    for role in roles:
        if role['actions'] == ['create']:
            operations.append({'actions': ['iam:CreateRole'] + (['iam:TagRole'] if role['tags'] else []),
                               'resource_arn': role['arn'], 'permissions_boundary': role['permissions_boundary']})
    for policy in policies:
        if policy['actions'] == ['create']:
            operations.append({'actions': ['iam:PutRolePolicy'], 'resource_arn': policy['role_arn'], 'policy_name': policy['name']})
    for profile in profiles:
        if profile['actions'] == ['create']:
            operations.append({'actions': ['iam:CreateInstanceProfile', 'iam:TagInstanceProfile', 'iam:AddRoleToInstanceProfile'],
                               'resource_arn': profile['arn'], 'role_arn': profile['role_arn']})
    pass_role = [{'role_arn': roles[0]['arn'], 'service': 'codebuild.amazonaws.com'}] if (
        stage == 'builder' and any(r['type'] == 'aws_codebuild_project' and r['change']['actions'] == ['create'] for r in managed)) else []
    if any(profile['actions'] == ['create'] for profile in profiles):
        # IAM requires PassRole when adding the role to the instance profile,
        # before a later EC2 launch ever occurs. Surface this prerequisite now.
        pass_role.append({'role_arn': roles[0]['arn'], 'service': 'ec2.amazonaws.com',
                          'required_at': 'iam:AddRoleToInstanceProfile'})
    future_pass_role = [{'role_arn': roles[0]['arn'], 'service': 'ec2.amazonaws.com',
                         'required_at': 'separately reviewed AMI builder launch'}] if stage == 'image-builder' else []
    return {'roles': roles, 'inline_policies': policies, 'instance_profiles': profiles, 'pass_role': pass_role,
        'current_plan_iam_operations': operations, 'later_stage_pass_role': future_pass_role,
        'grant_requested_by_this_tool': False,
        'cleanup': 'Use a fresh reviewed plan against this original backend. Builder ECR repositories have prevent_destroy and remain retained; no image purge is authorized.'}


def session(config):
    import boto3
    sdk = boto3.Session(profile_name=config['aws_profile'], region_name=config['region'])
    identity = sdk.client('sts').get_caller_identity()
    expected = 'arn:aws:sts::' + config['account_id'] + ':assumed-role/' + config['operator_role_arn'].rsplit('/', 1)[-1] + '/'
    require(identity['Account'] == config['account_id'] and identity['Arn'].startswith(expected), 'AWS identity changed')
    return sdk


def backend_snapshot(sdk, backend, directory, name):
    try:
        result = sdk.client('s3').get_object(Bucket=backend['bucket'], Key=backend['key'])
    except Exception as error:
        require(getattr(error, 'response', {}).get('Error', {}).get('Code') == 'NoSuchKey',
                'Cannot establish original backend ownership')
        return {'exists': False, 'key': backend['key']}
    try:
        raw = result['Body'].read()
    finally:
        result['Body'].close()
    state = json.loads(raw)
    path = directory / name
    path.write_bytes(raw); path.chmod(0o600)
    return {'exists': True, 'key': backend['key'], 'sha256': digest(path),
            'lineage': state['lineage'], 'serial': state['serial'], 'path': str(path)}


def same_backend(before, after):
    return {k: v for k, v in before.items() if k != 'path'} == {k: v for k, v in after.items() if k != 'path'}


def resource_absent(call, missing_code):
    try:
        call()
    except Exception as error:
        require(getattr(error, 'response', {}).get('Error', {}).get('Code') == missing_code,
                'Ownership read failed; absence is not established')
        return
    raise ValueError('Planned creation already exists outside the original state')


def ownership_checks(managed, config, variables, sdk):
    """Creation collisions require explicit imports; never remove or adopt them here."""
    iam = sdk.client('iam')
    for resource in managed:
        if resource['change']['actions'] != ['create']:
            continue  # The fresh plan has already refreshed these original state owners.
        values, kind = resource['change']['after'], resource['type']
        if kind == 'aws_iam_role':
            resource_absent(lambda: iam.get_role(RoleName=values['name']), 'NoSuchEntity')
        elif kind == 'aws_iam_instance_profile':
            resource_absent(lambda: iam.get_instance_profile(InstanceProfileName=values['name']), 'NoSuchEntity')
        elif kind == 'aws_ecr_repository':
            resource_absent(lambda: sdk.client('ecr').describe_repositories(repositoryNames=[values['name']]), 'RepositoryNotFoundException')
        elif kind == 'aws_codebuild_project':
            require(not sdk.client('codebuild').batch_get_projects(names=[values['name']])['projects'],
                    'Builder project already exists outside the original state')
        elif kind == 'aws_security_group':
            groups = sdk.client('ec2').describe_security_groups(Filters=[{'Name': 'group-name', 'Values': [values['name']]},
                {'Name': 'vpc-id', 'Values': [values['vpc_id']]}])['SecurityGroups']
            require(not groups, 'Builder network already exists outside the original state')
        elif kind == 'aws_vpc_endpoint':
            endpoints = sdk.client('ec2').describe_vpc_endpoints(Filters=[{'Name': 'vpc-id', 'Values': [values['vpc_id']]},
                {'Name': 'service-name', 'Values': [values['service_name']]}])['VpcEndpoints']
            require(not endpoints, 'Private SSM endpoint already exists; reconcile its original owner')
        elif kind == 'aws_vpc_security_group_ingress_rule':
            if values.get('security_group_id') and values.get('referenced_security_group_id'):
                rules = sdk.client('ec2').describe_security_group_rules(Filters=[{'Name': 'group-id', 'Values': [values['security_group_id']]}])['SecurityGroupRules']
                require(not any(not r['IsEgress'] and r['IpProtocol'] == 'tcp' and r.get('FromPort') == r.get('ToPort') == 443
                    and r.get('ReferencedGroupInfo', {}).get('GroupId') == values['referenced_security_group_id'] for r in rules),
                    'Builder endpoint ingress already exists outside the original state')
        elif kind == 'aws_acm_certificate':
            for page in sdk.client('acm').get_paginator('list_certificates').paginate():
                require(not any(cert.get('DomainName') == variables['gitlab_domain'] for cert in page['CertificateSummaryList']),
                        'GitLab certificate already exists; reconcile its original owner')
        elif kind == 'aws_iam_role_policy':
            role_name = values.get('role')
            if role_name:
                resource_absent(lambda: iam.get_role_policy(RoleName=role_name, PolicyName=values['name']), 'NoSuchEntity')
        else:
            require(kind.startswith('tls_'), 'No ownership check for this resource type')


def prepare(config_path, work, stage):
    preparer_sha256 = digest(__file__)
    config_path, work = config_path.resolve(), work.resolve()
    mode = config_path.stat()
    require(mode.st_uid == os.getuid() and stat.S_IMODE(mode.st_mode) == 0o600,
            'Foundation config must be owned by this user with mode 0600')
    config = json.loads(config_path.read_text())
    variables = validate(config, stage)
    require(not work.exists() and not work.is_relative_to(ROOT), 'Use a fresh private work directory outside the checkout')
    work.mkdir(parents=True, mode=0o700)
    source, backend_name = STAGES[stage]
    source = RUNNERS / source
    env = environment(config, work)
    revision = execute(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], env, work / 'source-revision.private.log').stdout.decode().strip()
    require(revision == config['source_revision'], 'Selected source revision differs from the reviewed configuration')
    execute(['git', '-C', str(ROOT), 'diff', '--exit-code', 'HEAD', '--', str(source)], env, work / 'source-clean.private.log')
    executable = execution_sources(revision, [source, ROOT / 'modules/source-control/gitlab/scripts'])
    identity = json.loads(execute(['aws', 'sts', 'get-caller-identity', '--output', 'json'], env, work / 'identity.private.json').stdout)
    expected = 'arn:aws:sts::' + config['account_id'] + ':assumed-role/' + config['operator_role_arn'].split(':role/', 1)[1].rsplit('/', 1)[-1] + '/'
    require(identity['Account'] == config['account_id'] and identity['Arn'].startswith(expected), 'Selected profile resolves to another account or role')
    private_root = work / 'infra'
    private_root.mkdir(mode=0o700)
    manifest = {}
    for path in sorted(source.glob('*.tf')):
        tracked = execute(['git', '-C', str(ROOT), 'ls-files', '--error-unmatch', str(path)], env, work / 'source-file.private.log')
        require(bool(tracked.stdout), 'Untracked Terraform input in selected foundation')
        shutil.copyfile(path, private_root / path.name)
        (private_root / path.name).chmod(0o600)
        manifest[str(path.relative_to(ROOT))] = digest(path)
    source_lock = source / '.terraform.lock.hcl'
    locked = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '--error-unmatch', str(source_lock)],
                            capture_output=True, check=False).returncode == 0
    if locked:
        shutil.copyfile(source_lock, private_root / source_lock.name)
        (private_root / source_lock.name).chmod(0o600)
    backend = {'bucket': 'adp-terraform-state-' + config['account_id'], 'key': f'dev/modules/{backend_name}/terraform.tfstate',
               'region': config['region'], 'encrypt': True, 'use_lockfile': True}
    original_backend = backend_snapshot(session(config), backend, work, 'original-backend.private.json')
    private_json(work / 'backend.tfvars.json', backend)
    private_json(work / 'inputs.tfvars.json', variables)
    tf = ['terraform', '-chdir=' + str(private_root)]
    execute(tf + ['init', '-input=false', '-reconfigure', '-backend-config=' + str(work / 'backend.tfvars.json')]
            + (['-lockfile=readonly'] if locked else []), env, work / 'init.private.log')
    # Planning never writes a lock object; apply remains the separately reviewed native stage.
    execute(tf + ['plan', '-input=false', '-lock=false', '-no-color', '-detailed-exitcode',
        '-var-file=' + str(work / 'inputs.tfvars.json'), '-out=' + str(work / 'plan.tfplan')], env, work / 'plan.private.log', (0, 2))
    (work / 'plan.tfplan').chmod(0o600)
    plan = json.loads(execute(tf + ['show', '-json', str(work / 'plan.tfplan')], env, work / 'plan.private.json').stdout)
    managed = check_plan(plan, stage, config, variables)
    private_json(work / 'access-prerequisites.private.json', access_handoff(managed, config, stage))
    receipt = {'schema_version': 1, 'status': 'plan_ready_for_native_review', 'stage': stage,
        'created_at': datetime.now(timezone.utc).isoformat(), 'source_revision': revision, 'source_files': manifest,
        'execution_sources': executable,
        'preparer_sha256': preparer_sha256, 'config_sha256': digest(config_path),
        'provider_lock_sha256': digest(private_root / '.terraform.lock.hcl'),
        'source_provider_lock_sha256': digest(source_lock) if locked else None,
        'backend_metadata_sha256': digest(work / 'terraform-data/terraform.tfstate'),
        'account_id': config['account_id'], 'region': config['region'], 'environment': 'dev', 'profile': config['aws_profile'],
        'operator_role_arn': config['operator_role_arn'], 'backend': backend,
        'original_backend': original_backend,
        'plan': {'path': str(work / 'plan.tfplan'), 'sha256': digest(work / 'plan.tfplan'),
                 'json_path': str(work / 'plan.private.json'), 'json_sha256': digest(work / 'plan.private.json')},
        'managed_actions': {r['address']: r['change']['actions'] for r in managed},
        'access_handoff': str(work / 'access-prerequisites.private.json'), 'native_execution_approval': False,
        'applied': False, 'runners_ready': False,
        'remaining': ['Review live ownership and exact prerequisite IAM against the saved plan before applying.',
                      'Retain the canonical CA/export, group registration, image/AMI and live runner qualification gates.']}
    require(digest(__file__) == preparer_sha256, 'Planner changed during preparation; prepare a fresh plan')
    private_json(work / 'runner-foundation.json', receipt)
    return work / 'runner-foundation.json'


def load_review(config_path, receipt_path, approved_hash):
    config_path, receipt_path = config_path.resolve(), receipt_path.resolve()
    require(stat.S_IMODE(config_path.stat().st_mode) == 0o600 and config_path.stat().st_uid == os.getuid(),
            'Use the original private configuration')
    config, receipt = json.loads(config_path.read_text()), json.loads(receipt_path.read_text())
    stage, work = receipt['stage'], receipt_path.parent
    variables = validate(config, stage)
    require(receipt['status'] == 'plan_ready_for_native_review' and receipt['applied'] is False,
            'Receipt is not a prepared foundation plan')
    require(receipt['preparer_sha256'] == digest(__file__) and receipt['config_sha256'] == digest(config_path),
            'Planner or private configuration changed; prepare a new plan')
    require(re.fullmatch(r'[0-9a-f]{64}', approved_hash) and receipt['plan']['sha256'] == approved_hash
            and Path(receipt['plan']['path']) == work / 'plan.tfplan' and digest(work / 'plan.tfplan') == approved_hash,
            'Approved plan hash or path differs')
    require(digest(work / 'plan.private.json') == receipt['plan']['json_sha256'], 'Plan JSON changed')
    require(receipt['backend'] == {'bucket': 'adp-terraform-state-' + config['account_id'],
            'key': 'dev/modules/' + STAGES[stage][1] + '/terraform.tfstate', 'region': config['region'],
            'encrypt': True, 'use_lockfile': True}, 'Original backend binding differs')
    require(json.loads((work / 'backend.tfvars.json').read_text()) == receipt['backend']
            and json.loads((work / 'inputs.tfvars.json').read_text()) == variables, 'Terraform inputs changed')
    infra = work / 'infra'
    require({p.name for p in infra.glob('*.tf')} == {Path(p).name for p in receipt['source_files']}
            and not list(infra.glob('*.tf.json')) and not list(infra.glob('*.tfvars*')),
            'Private root contains unreviewed Terraform files')
    require(all(digest(ROOT / path) == expected == digest(infra / Path(path).name)
                for path, expected in receipt['source_files'].items()), 'Foundation source changed')
    require(digest(infra / '.terraform.lock.hcl') == receipt['provider_lock_sha256'], 'Provider selections changed')
    require(digest(work / 'terraform-data/terraform.tfstate') == receipt['backend_metadata_sha256'],
            'Initialized backend metadata changed')
    if receipt['source_provider_lock_sha256']:
        require(digest(RUNNERS / STAGES[stage][0] / '.terraform.lock.hcl') == receipt['source_provider_lock_sha256'],
                'Committed provider lock changed')
    env = environment(config, work)
    current = execute(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], env, work / 'execution-source.private.log').stdout.decode().strip()
    require(current == config['source_revision'] == receipt['source_revision'], 'Source revision changed; replan')
    require(execution_sources(current, [RUNNERS / STAGES[stage][0], ROOT / 'modules/source-control/gitlab/scripts'])
            == receipt['execution_sources'], 'Executable source inventory changed')
    execute(['git', '-C', str(ROOT), 'diff', '--exit-code', 'HEAD', '--', str(RUNNERS / STAGES[stage][0])],
            env, work / 'execution-source-clean.private.log')
    tf = ['terraform', '-chdir=' + str(infra)]
    original = json.loads(execute(tf + ['show', '-json', str(work / 'plan.tfplan')], env, work / 'approved-plan-readback.private.json').stdout)
    require(original == json.loads((work / 'plan.private.json').read_text()), 'Saved binary plan readback differs')
    managed = check_plan(original, stage, config, variables)
    sdk = session(config)
    observed = backend_snapshot(sdk, receipt['backend'], work, 'execution-before-backend.private.json')
    require(same_backend(receipt['original_backend'], observed), 'Original backend changed after approval; replan')
    return config, receipt, variables, work, tf, env, sdk, managed


def run_approved(config_path, receipt_path, approved_hash):
    config, receipt, variables, work, tf, env, sdk, reviewed = load_review(config_path, receipt_path, approved_hash)
    require(not (work / 'foundation-execution.json').exists(), 'Execution already attempted; prepare a fresh plan')
    # A new full refresh must reproduce the reviewed managed actions exactly.
    fresh = work / 'fresh.tfplan'
    execute(tf + ['plan', '-input=false', '-lock=false', '-no-color', '-detailed-exitcode',
        '-var-file=' + str(work / 'inputs.tfvars.json'), '-out=' + str(fresh)], env, work / 'fresh-plan.private.log', (0, 2))
    fresh.chmod(0o600)
    plan = json.loads(execute(tf + ['show', '-json', str(fresh)], env, work / 'fresh-plan.private.json').stdout)
    managed = check_plan(plan, receipt['stage'], config, variables)
    require(managed == reviewed, 'Fresh managed plan differs from approved actions; review and replan')
    ownership_checks(managed, config, variables, sdk)
    require(same_backend(receipt['original_backend'], backend_snapshot(sdk, receipt['backend'], work, 'preapply-backend.private.json')),
            'Original backend changed during preview; replan')
    result = {'schema_version': 1, 'status': 'applying', 'stage': receipt['stage'],
        'started_at': datetime.now(timezone.utc).isoformat(), 'source_revision': config['source_revision'],
        'account_id': config['account_id'], 'profile': config['aws_profile'], 'backend': receipt['backend'],
        'approved_plan_sha256': approved_hash, 'fresh_plan_sha256': digest(fresh),
        'fresh_managed_actions_exact': True, 'fresh_ownership_passed': True, 'runners_ready': False}
    private_json(work / 'foundation-execution.json', result)
    try:
        execute(tf + ['apply', '-input=false', '-no-color', str(fresh)], env, work / 'apply.private.log')
        observed = backend_snapshot(sdk, receipt['backend'], work, 'applied-backend.private.json')
        require(observed['exists'], 'Applied foundation has no original backend state')
        if receipt['original_backend']['exists']:
            require(observed['lineage'] == receipt['original_backend']['lineage'], 'Original backend lineage changed')
        result['original_backend_after'] = observed
        final = work / 'final.tfplan'
        verify = execute(tf + ['plan', '-input=false', '-lock=false', '-no-color', '-detailed-exitcode',
            '-var-file=' + str(work / 'inputs.tfvars.json'), '-out=' + str(final)], env, work / 'final-plan.private.log', (0, 2))
        final.chmod(0o600)
        final_plan = json.loads(execute(tf + ['show', '-json', str(final)], env, work / 'final-plan.private.json').stdout)
        final_managed = check_plan(final_plan, receipt['stage'], config, variables)
        require(verify.returncode == 0 and all(r['change']['actions'] == ['no-op'] for r in final_managed),
                'Foundation apply completed with remaining drift')
        result.update(status='foundation_verified', final_plan_sha256=digest(final), final_plan_exit_code=0,
                      zero_managed_changes=True)
    except Exception:
        result['status'] = 'execution_failed_requires_reconciliation'
        try:
            result['failure_backend'] = backend_snapshot(sdk, receipt['backend'], work, 'failure-backend.private.json')
        except Exception:
            result['failure_backend_unavailable'] = True
        raise
    finally:
        result['finished_at'] = datetime.now(timezone.utc).isoformat()
        private_json(work / 'foundation-execution.json', result)
    return work / 'foundation-execution.json'


def same_trust_document(actual, expected):
    """IAM may return one AWS principal as a scalar instead of a singleton list."""
    def normalize(document):
        value = json.loads(json.dumps(document))
        if isinstance(value, dict) and isinstance(value.get('Statement'), list):
            for statement in value['Statement']:
                principal = statement.get('Principal') if isinstance(statement, dict) else None
                if isinstance(principal, dict):
                    aws = principal.get('AWS')
                    if isinstance(aws, list) and len(aws) == 1 and isinstance(aws[0], str):
                        principal['AWS'] = aws[0]
        return value
    return normalize(actual) == normalize(expected)


def reviewed_iam_imports(managed, selections, config, sdk):
    """Only coordinator-provisioned, exact desired IAM may enter this backend."""
    iam = sdk.client('iam')
    handoff = access_handoff(managed, config, 'image-builder' if any(r['type'] == 'aws_iam_instance_profile' for r in managed) else
                             ('builder' if any(r['type'] == 'aws_codebuild_project' for r in managed) else 'ca-exporter'))
    require(handoff['roles'] and selections, 'No supported IAM prerequisite imports selected')
    desired_role = handoff['roles'][0]
    role_name = desired_role['name']
    actual = iam.get_role(RoleName=role_name)['Role']
    require(actual['Arn'] == desired_role['arn'] and same_trust_document(actual['AssumeRolePolicyDocument'], desired_role['trust'])
            and actual.get('PermissionsBoundary', {}).get('PermissionsBoundaryArn') == desired_role['permissions_boundary']
            and {t['Key']: t['Value'] for t in actual.get('Tags', [])} == desired_role['tags'],
            'Existing IAM role differs from the approved trust, boundary or tags')
    attached = list(iam.get_paginator('list_attached_role_policies').paginate(RoleName=role_name))
    require(not any(p['AttachedPolicies'] for p in attached), 'Existing role has unrelated managed policies')
    desired_policies = {p['name']: p for p in handoff['inline_policies']}
    policy_names = [name for p in iam.get_paginator('list_role_policies').paginate(RoleName=role_name) for name in p['PolicyNames']]
    require(set(policy_names) == set(desired_policies), 'Existing role has missing or unrelated inline policies')
    expected = {desired_role['address']: role_name}
    for name, policy in desired_policies.items():
        require(iam.get_role_policy(RoleName=role_name, PolicyName=name)['PolicyDocument'] == policy['document'],
                'Existing inline policy differs from the exact approved document')
        expected[policy['address']] = role_name + ':' + name
    profiles = [p for page in iam.get_paginator('list_instance_profiles_for_role').paginate(RoleName=role_name)
                for p in page['InstanceProfiles']]
    require({p['Arn'] for p in profiles} == {p['arn'] for p in handoff['instance_profiles']},
            'Existing role has unexpected instance-profile consumers')
    for profile in handoff['instance_profiles']:
        live = iam.get_instance_profile(InstanceProfileName=profile['name'])['InstanceProfile']
        require(live['Arn'] == profile['arn'] and [r['Arn'] for r in live['Roles']] == [desired_role['arn']]
                and {t['Key']: t['Value'] for t in live.get('Tags', [])} == profile['tags'],
                'Existing instance profile role binding differs')
        expected[profile['address']] = profile['name']
    creates = {r['address'] for r in managed if r['change']['actions'] == ['create']}
    require(all(set(item) == {'address', 'id'} and item['address'] in creates
                and expected.get(item['address']) == item['id'] for item in selections)
            and len({item['address'] for item in selections}) == len(selections), 'Unsupported import address or ID')
    return selections


def import_approved(config_path, receipt_path, approved_hash, import_path):
    config, receipt, variables, work, tf, env, sdk, managed = load_review(config_path, receipt_path, approved_hash)
    require(receipt['stage'] != 'tls', 'TLS private key ownership cannot be imported through IAM prerequisites')
    require(not (work / 'foundation-imports.json').exists() and not (work / 'foundation-execution.json').exists(),
            'An operation already started; reconcile and replan')
    require(import_path.stat().st_uid == os.getuid() and stat.S_IMODE(import_path.stat().st_mode) == 0o600,
            'Imports must be a private reviewed file')
    document = json.loads(import_path.read_text())
    require(set(document) == {'schema_version', 'imports'} and document['schema_version'] == 1
            and isinstance(document['imports'], list), 'Invalid prerequisite import manifest')
    selected = reviewed_iam_imports(managed, document['imports'], config, sdk)
    result = {'status': 'importing', 'source_revision': config['source_revision'], 'backend': receipt['backend'],
              'approved_plan_sha256': approved_hash, 'import_manifest_sha256': digest(import_path),
              'completed': [], 'cloud_iam_mutations': False, 'runners_ready': False}
    private_json(work / 'foundation-imports.json', result)
    try:
        for index, item in enumerate(selected):
            execute(tf + ['import', '-input=false', '-no-color', '-var-file=' + str(work / 'inputs.tfvars.json'),
                          item['address'], item['id']], env, work / f'import-{index:02d}.private.log')
            result['completed'].append(item)
            private_json(work / 'foundation-imports.json', result)
        observed = backend_snapshot(sdk, receipt['backend'], work, 'imported-backend.private.json')
        require(observed['exists'] and (not receipt['original_backend']['exists'] or
                observed['lineage'] == receipt['original_backend']['lineage']), 'Imported state ownership differs')
        result['original_backend_after'] = observed
        result['status'] = 'imports_complete_fresh_reviewed_plan_required'
    except Exception:
        result['status'] = 'import_failed_reconcile_original_state_before_replanning'
        raise
    finally:
        result['finished_at'] = datetime.now(timezone.utc).isoformat()
        private_json(work / 'foundation-imports.json', result)
    # Never replay the old creation plan after a coordinator import.
    return work / 'foundation-imports.json'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--stage', choices=STAGES)
    parser.add_argument('--execute', action='store_true', help='Execute only the explicitly reviewed saved foundation plan')
    parser.add_argument('--import-prerequisites', type=Path, help='Import exact coordinator-provisioned IAM, then stop for a fresh plan')
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--approved-plan-sha256')
    args = parser.parse_args()
    try:
        if args.execute or args.import_prerequisites:
            require(args.receipt is not None and args.approved_plan_sha256 and args.stage is None and args.work_dir is None,
                    'Execution requires the reviewed receipt and exact plan hash')
            require(not (args.execute and args.import_prerequisites), 'Import and apply are separate review stages')
            if args.import_prerequisites:
                receipt = import_approved(args.config, args.receipt, args.approved_plan_sha256, args.import_prerequisites)
                print(f'Runner prerequisites imported; prepare a fresh reviewed plan. Private receipt: {receipt}')
            else:
                receipt = run_approved(args.config, args.receipt, args.approved_plan_sha256)
                print(f'Runner foundation verified; private receipt: {receipt}')
        else:
            require(args.stage is not None and args.work_dir is not None and args.receipt is None and args.approved_plan_sha256 is None,
                    'Planning requires an explicit stage and fresh work directory')
            receipt = prepare(args.config, args.work_dir, args.stage)
            print(f'Runner foundation plan prepared; private receipt: {receipt}')
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, 'Runner foundation stopped; inspect private evidence and reconcile any recorded execution before retrying.\n')


if __name__ == '__main__':
    main()
