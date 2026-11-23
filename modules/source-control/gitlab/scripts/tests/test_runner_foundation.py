"""Foundation planning stays target-bound and cannot activate an unqualified runner."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'prepare-runner-foundation.py'
spec = importlib.util.spec_from_file_location('runner_foundation', SCRIPT)
foundation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(foundation)


@pytest.fixture
def config():
    return {'schema_version': 1, 'account_id': '123456789012', 'region': 'us-east-1', 'environment': 'dev',
            'aws_profile': 'reviewed', 'operator_role_arn': 'arn:aws:iam::123456789012:role/operator',
            'source_revision': 'a' * 40}


def plan(config, stage='ca-exporter'):
    return {'complete': True, 'errored': False, 'applyable': True,
            'variables': {'account_id': {'value': config['account_id']}, 'aws_region': {'value': config['region']}},
            'resource_changes': [{'mode': 'managed', 'type': 'aws_iam_role', 'address': 'aws_iam_role.runner_ca_exporter',
                'change': {'actions': ['create'], 'after': {'name': 'adp-dev-gitlab-runner-ca-exporter',
                    'assume_role_policy': json.dumps({'Version': '2012-10-17', 'Statement': []}), 'tags': {}}}}]}


@pytest.mark.parametrize('field,value', [('account_id', 'other'), ('environment', 'prod'), ('source_revision', 'main'),
                                      ('operator_role_arn', 'arn:aws:iam::123456789012:root'), ('aws_profile', 'profile;id')])
def test_rejects_unbound_targets(config, field, value):
    with pytest.raises(ValueError):
        foundation.validate({**config, field: value}, 'builder')


def test_rejects_secret_and_unreviewed_variable_inputs(config):
    with pytest.raises(ValueError):
        foundation.validate({**config, 'runner_token': 'never-a-configuration-input'}, 'builder')


def test_exporter_trust_is_explicit_and_separate(config):
    for trust in ([], ['arn:aws:iam::123456789012:root'], ['arn:aws:iam::000000000000:role/other'],
                  ['arn:aws:iam::123456789012:role/adp-dev-gitlab-runner-ca-exporter']):
        with pytest.raises(ValueError):
            foundation.validate({**config, 'trusted_operator_role_arns': trust}, 'ca-exporter')
    inputs = foundation.validate({**config, 'trusted_operator_role_arns': [config['operator_role_arn']]}, 'ca-exporter')
    assert inputs['trusted_operator_role_arns'] == [config['operator_role_arn']]


def test_builder_network_uses_existing_tf_endpoint_list_schema(config):
    network = {'vpc_id': 'vpc-00000000', 'interface_endpoint_ids': [f'vpce-{n:08x}' for n in range(4)]}
    inputs = foundation.validate({**config, 'builder_network': network}, 'image-builder')
    assert inputs['builder_network'] == network
    assert 'aws_security_group.image_builder[0]' in foundation.expected_resources('image-builder', inputs)
    with pytest.raises(ValueError):
        foundation.validate({**config, 'builder_network': {**network, 'interface_endpoint_ids': ['vpce-00000000'] * 4}}, 'image-builder')


def test_missing_ssm_services_can_be_owned_in_an_exact_private_subnet(config):
    network = {'vpc_id': 'vpc-00000000', 'interface_endpoint_ids': ['vpce-00000001', 'vpce-00000002'],
               'private_ssm_subnet_id': 'subnet-00000001'}
    inputs = foundation.validate({**config, 'builder_network': network}, 'image-builder')
    assert 'aws_vpc_endpoint.builder_ssm["ssm"]' in foundation.expected_resources('image-builder', inputs)
    assert 'aws_vpc_endpoint.builder_ssm["ssmmessages"]' in foundation.expected_resources('image-builder', inputs)
    with pytest.raises(ValueError):
        foundation.validate({**config, 'builder_network': {**network, 'private_ssm_subnet_id': 'unbound'}}, 'image-builder')


def test_endpoint_ingress_destinations_come_from_exact_vpc_endpoint_plan_data():
    variables = {'account_id': '123456789012', 'aws_region': 'us-east-1', 'builder_network': {'vpc_id': 'vpc-00000000',
                 'interface_endpoint_ids': ['vpce-00000001'], 'standalone_ingress_group_ids': ['sg-00000007']}}
    values = {'id': 'vpce-00000001', 'vpc_id': 'vpc-00000000', 'vpc_endpoint_type': 'Interface',
              'state': 'available', 'private_dns_enabled': True, 'security_group_ids': ['sg-00000007']}
    group = {'id': 'sg-00000007', 'vpc_id': 'vpc-00000000',
             'arn': 'arn:aws:ec2:us-east-1:123456789012:security-group/sg-00000007'}
    rule_ids = {'ids': []}
    rule = {'security_group_id': 'sg-00000007', 'is_egress': False, 'ip_protocol': 'tcp',
            'from_port': 0, 'to_port': 65535, 'cidr_ipv4': '10.0.0.0/16'}
    p = {'prior_state': {'values': {'root_module': {'resources': [
        {'mode': 'data', 'address': 'data.aws_vpc_endpoint.builder["vpce-00000001"]', 'values': values},
        {'mode': 'data', 'address': 'data.aws_vpc.builder[0]', 'values': {'id': 'vpc-00000000', 'cidr_block': '10.0.0.0/16'}},
        {'mode': 'data', 'address': 'data.aws_security_group.builder_endpoint["sg-00000007"]', 'values': group},
        {'mode': 'data', 'address': 'data.aws_vpc_security_group_rules.builder_endpoint["sg-00000007"]', 'values': rule_ids},
        {'mode': 'data', 'address': 'data.aws_vpc_security_group_rule.builder_endpoint["sgr-00000001"]', 'values': rule}]}}}}
    assert foundation.endpoint_ingress_addresses(p, variables) == {'aws_vpc_security_group_ingress_rule.builder_existing_endpoint["sg-00000007"]'}
    variables['builder_network'].pop('standalone_ingress_group_ids')
    with pytest.raises(ValueError):
        foundation.endpoint_ingress_addresses(p, variables)
    rule_ids['ids'] = ['sgr-00000001']
    assert foundation.endpoint_ingress_addresses(p, variables) == set()
    for change in ({'is_egress': True}, {'ip_protocol': 'udp'}, {'from_port': 8080}, {'to_port': 442}, {'cidr_ipv4': '10.1.0.0/16'}):
        original = dict(rule); rule.update(change)
        with pytest.raises(ValueError):
            foundation.endpoint_ingress_addresses(p, variables)
        rule.clear(); rule.update(original)
    values['vpc_id'] = 'vpc-00000099'
    with pytest.raises(ValueError):
        foundation.endpoint_ingress_addresses(p, variables)


def test_named_profile_cannot_be_shadowed_by_inherited_credentials_or_terraform_arguments(config, tmp_path):
    with patch.dict(os.environ, {'AWS_ACCESS_KEY_ID': 'synthetic', 'AWS_SECRET_ACCESS_KEY': 'synthetic',
                                'AWS_ROLE_ARN': 'other', 'AWS_WEB_IDENTITY_TOKEN_FILE': 'other',
                                'TF_VAR_account_id': 'other', 'TF_CLI_ARGS_plan': '-target=other'}):
        env = foundation.environment(config, tmp_path)
    assert env['AWS_PROFILE'] == env['AWS_DEFAULT_PROFILE'] == 'reviewed'
    assert not any(k in env for k in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_ROLE_ARN', 'AWS_WEB_IDENTITY_TOKEN_FILE',
                                     'TF_VAR_account_id', 'TF_CLI_ARGS_plan'))


@pytest.mark.parametrize('actions', [['update'], ['delete'], ['delete', 'create'], ['create', 'delete']])
def test_refuses_updates_deletes_and_replacements(config, actions):
    p = plan(config)
    p['resource_changes'][0]['change']['actions'] = actions
    with pytest.raises(ValueError):
        foundation.check_plan(p, 'ca-exporter', config, {})


def test_refuses_incomplete_wrong_target_and_foreign_resources(config):
    cases = [dict(plan(config), complete=False), dict(plan(config), deferred_changes=[{}])]
    wrong_target = plan(config)
    wrong_target['variables']['account_id']['value'] = '000000000000'
    foreign = plan(config)
    foreign['resource_changes'].append({'mode': 'managed', 'address': 'aws_iam_role.admin', 'change': {'actions': ['create']}})
    for p in [*cases, wrong_target, foreign]:
        with pytest.raises(ValueError):
            foundation.check_plan(p, 'ca-exporter', config, {})


def test_imported_unchanged_identity_can_be_replanned_without_create(config):
    p = plan(config)
    p['resource_changes'][0]['change']['actions'] = ['no-op']
    p['applyable'] = False
    assert foundation.check_plan(p, 'ca-exporter', config, {})[0]['change']['actions'] == ['no-op']


def test_materialized_handoff_never_approves_activation(config):
    result = foundation.access_handoff(plan(config)['resource_changes'], config, 'ca-exporter')
    assert result['roles'][0]['arn'] == 'arn:aws:iam::123456789012:role/adp-dev-gitlab-runner-ca-exporter'
    assert result['pass_role'] == [] and result['grant_requested_by_this_tool'] is False


def test_instance_profile_add_requires_current_passrole_before_an_ec2_launch(config):
    managed = [{
        'type': 'aws_iam_role', 'address': 'aws_iam_role.image_builder',
        'change': {'actions': ['create'], 'after': {'name': 'adp-dev-gitlab-runner-image-builder',
                                                 'assume_role_policy': '{"Statement": []}', 'tags': {}}},
    }, {
        'type': 'aws_iam_instance_profile', 'address': 'aws_iam_instance_profile.image_builder',
        'change': {'actions': ['create'], 'after': {'name': 'adp-dev-gitlab-runner-image-builder', 'tags': {}}},
    }]
    handoff = foundation.access_handoff(managed, config, 'image-builder')
    assert handoff['pass_role'] == [{
        'role_arn': 'arn:aws:iam::123456789012:role/adp-dev-gitlab-runner-image-builder',
        'service': 'ec2.amazonaws.com', 'required_at': 'iam:AddRoleToInstanceProfile',
    }]
    managed[1]['change']['actions'] = ['no-op']
    assert foundation.access_handoff(managed, config, 'image-builder')['pass_role'] == []


def test_existing_work_directory_rejected_before_any_command(config, tmp_path):
    config_path = tmp_path / 'config.json'
    config_path.write_text(json.dumps(config)); config_path.chmod(0o600)
    destination = tmp_path / 'existing'; destination.mkdir()
    with patch.object(foundation, 'execute') as execute, pytest.raises(ValueError):
        foundation.prepare(config_path, destination, 'builder')
    execute.assert_not_called()


def test_world_readable_config_rejected_before_any_command(config, tmp_path):
    config_path = tmp_path / 'config.json'
    config_path.write_text(json.dumps(config)); config_path.chmod(0o644)
    with patch.object(foundation, 'execute') as execute, pytest.raises(ValueError):
        foundation.prepare(config_path, tmp_path / 'new', 'builder')
    execute.assert_not_called()


def test_tls_has_exact_hostname_no_iam_and_no_private_keys_in_handoff(config):
    inputs = foundation.validate({**config, 'private_zone_name': 'dev.example.internal',
                                 'gitlab_domain': 'gitlab.dev.example.internal'}, 'tls')
    resources = [{'address': a, 'type': a.split('.')[0], 'change': {'actions': ['create'], 'after': {}}}
                 for a in foundation.expected_resources('tls', inputs)]
    handoff = foundation.access_handoff(resources, config, 'tls')
    assert len(resources) == 6 and handoff['roles'] == handoff['pass_role'] == handoff['current_plan_iam_operations'] == []
    with pytest.raises(ValueError):
        foundation.validate({**config, 'private_zone_name': 'dev.example.internal', 'gitlab_domain': '*.dev.example.internal'}, 'tls')


def test_changed_source_plan_values_stop_before_any_apply(config, tmp_path):
    original = plan(config)['resource_changes']
    fresh_plan = plan(config)
    fresh_plan['resource_changes'][0]['change']['after']['name'] = 'different-role'
    calls = []

    def command(args, env, log, allowed=(0,)):
        calls.append(args)
        (tmp_path / 'fresh.tfplan').write_bytes(b'fresh')
        return SimpleNamespace(stdout=json.dumps(fresh_plan).encode(), returncode=0)

    loaded = (config, {'stage': 'ca-exporter'}, {}, tmp_path, ['terraform'], {}, object(), original)
    with patch.object(foundation, 'load_review', return_value=loaded), patch.object(foundation, 'execute', side_effect=command), pytest.raises(ValueError):
        foundation.run_approved(tmp_path / 'config', tmp_path / 'receipt', 'a' * 64)
    assert not any('apply' in args for args in calls)


def test_ownership_denial_is_not_missing_resource():
    class Denied(Exception):
        response = {'Error': {'Code': 'AccessDenied'}}
    with pytest.raises(ValueError):
        foundation.resource_absent(lambda: (_ for _ in ()).throw(Denied()), 'NoSuchEntity')


def test_original_backend_comparison_ignores_only_private_copy_location():
    before = {'exists': True, 'key': 'dev/original', 'sha256': 'a' * 64, 'lineage': 'original', 'serial': 5, 'path': '/before'}
    assert foundation.same_backend(before, {**before, 'path': '/after'})
    for field, value in [('sha256', 'b' * 64), ('key', 'other'), ('lineage', 'foreign'), ('serial', 6), ('exists', False)]:
        assert not foundation.same_backend(before, {**before, field: value})


def test_new_coordinator_role_requires_exact_trust_and_no_unrelated_permissions(config):
    managed = plan(config)['resource_changes']
    role = {'Arn': 'arn:aws:iam::123456789012:role/adp-dev-gitlab-runner-ca-exporter',
            'AssumeRolePolicyDocument': {'Version': '2012-10-17', 'Statement': []}, 'Tags': []}

    class Iam:
        def get_role(self, **kwargs):
            return {'Role': role}
        def get_paginator(self, name):
            values = {'list_attached_role_policies': {'AttachedPolicies': []},
                      'list_role_policies': {'PolicyNames': []},
                      'list_instance_profiles_for_role': {'InstanceProfiles': []}}
            return SimpleNamespace(paginate=lambda **kwargs: [values[name]])

    sdk = SimpleNamespace(client=lambda service: Iam())
    selection = [{'address': 'aws_iam_role.runner_ca_exporter', 'id': 'adp-dev-gitlab-runner-ca-exporter'}]
    assert foundation.reviewed_iam_imports(managed, selection, config, sdk) == selection
    expected = {'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow', 'Action': 'sts:AssumeRole',
                'Principal': {'AWS': [config['operator_role_arn']]}}]}
    managed[0]['change']['after']['assume_role_policy'] = json.dumps(expected)
    role['AssumeRolePolicyDocument'] = json.loads(json.dumps(expected))
    role['AssumeRolePolicyDocument']['Statement'][0]['Principal']['AWS'] = config['operator_role_arn']
    assert foundation.reviewed_iam_imports(managed, selection, config, sdk) == selection
    for change in ({'Principal': {'AWS': [config['operator_role_arn'], 'arn:aws:iam::123456789012:role/extra']}},
                   {'Principal': {'AWS': 'arn:aws:iam::123456789012:role/extra'}},
                   {'Condition': {'StringEquals': {'sts:ExternalId': 'changed'}}},
                   {'Action': ['sts:AssumeRole']}, {'Effect': 'Deny'}):
        wrong = json.loads(json.dumps(role['AssumeRolePolicyDocument']))
        wrong['Statement'][0].update(change)
        assert not foundation.same_trust_document(wrong, expected)
    # Only Principal.AWS is normalized; Service and every other field stay exact.
    assert not foundation.same_trust_document(
        {'Statement': [{'Principal': {'Service': 'ec2.amazonaws.com'}}]},
        {'Statement': [{'Principal': {'Service': ['ec2.amazonaws.com']}}]})
    with pytest.raises(ValueError):
        foundation.reviewed_iam_imports(managed, [{'address': 'aws_iam_role.admin', 'id': 'admin'}], config, sdk)
    role['AssumeRolePolicyDocument']['Statement'] = [{'Effect': 'Allow', 'Principal': '*', 'Action': 'sts:AssumeRole'}]
    with pytest.raises(ValueError):
        foundation.reviewed_iam_imports(managed, selection, config, sdk)
