"""The optional builder retires through its own state, without runtime deletion."""

import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    'paid_builder_teardown', ROOT / 'modules/domain-apps/superplane/scripts/teardown_infrastructure.py')
t = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(t)
engine = t.engine()
ACCOUNT = '123456789012'
REGION = 'us-east-1'
PROJECT = 'adp-dev-superplane-paid-worker'
ROLE = 'adp-dev-codebuild-superplane-paid-worker'
BOUNDARY = 'adp-dev-superplane-paid-build-boundary'
ROLE_ARN = f'arn:aws:iam::{ACCOUNT}:role/{ROLE}'
POLICY_ARN = f'arn:aws:iam::{ACCOUNT}:policy/{BOUNDARY}'
TAGS = {'Environment': 'dev', 'superplane-component': 'paid-worker-build'}
POLICY = {'Version': '2012-10-17', 'Statement': []}


def fixtures():
    rows = [
        ('aws_cloudwatch_log_group', 'build', {'name': '/aws/codebuild/' + PROJECT,
         'arn': f'arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/codebuild/{PROJECT}'}),
        ('aws_codebuild_project', 'build', {'name': PROJECT,
         'arn': f'arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{PROJECT}', 'service_role': ROLE_ARN}),
        ('aws_iam_policy', 'boundary', {'name': BOUNDARY, 'arn': POLICY_ARN, 'policy_id': 'ANPAORIGINAL'}),
        ('aws_iam_role', 'build', {'name': ROLE, 'arn': ROLE_ARN, 'unique_id': 'AROAORIGINAL',
         'permissions_boundary': POLICY_ARN, 'assume_role_policy': json.dumps(POLICY)}),
        ('aws_iam_role_policy', 'build', {'name': 'build-scope', 'role': ROLE,
         'id': ROLE + ':build-scope', 'policy': json.dumps(POLICY)}),
    ]
    return {'resources': [
        {'mode': 'managed', 'type': kind, 'name': name,
         'instances': [{'index_key': 'paid', 'attributes': dict(attrs, tags_all=TAGS)}]}
        for kind, name, attrs in rows]}


class Reads:
    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        operation = args[1]
        if operation in self.overrides:
            return copy.deepcopy(self.overrides[operation])
        responses = {
            'get-role': {'Role': {'RoleId': 'AROAORIGINAL',
                'AssumeRolePolicyDocument': POLICY,
                'PermissionsBoundary': {'PermissionsBoundaryArn': POLICY_ARN},
                'Tags': [{'Key': k, 'Value': v} for k, v in TAGS.items()]}},
            'list-attached-role-policies': {'AttachedPolicies': []},
            'list-role-policies': {'PolicyNames': ['build-scope']},
            'list-instance-profiles-for-role': {'InstanceProfiles': []},
            'get-role-policy': {'PolicyDocument': POLICY},
            'get-policy': {'Policy': {'PolicyId': 'ANPAORIGINAL'}},
            'list-entities-for-policy': {'PolicyGroups': [], 'PolicyUsers': [], 'PolicyRoles': []},
            'batch-get-projects': {'projects': [{'arn': f'arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{PROJECT}',
                'serviceRole': ROLE_ARN, 'tags': [{'key': k, 'value': v} for k, v in TAGS.items()]}]},
            'list-builds-for-project': {'ids': [PROJECT + ':finished']},
            'batch-get-builds': {'builds': [{'projectName': PROJECT, 'buildStatus': 'SUCCEEDED'}]},
        }
        assert operation in responses, 'unexpected or mutating operation: ' + operation
        return copy.deepcopy(responses[operation])


def check(state=None, overrides=None):
    reads = Reads(overrides)
    t.check_paid_builder(SimpleNamespace(aws=reads, instances=engine.instances),
                         state or fixtures(), ACCOUNT, REGION, 'dev')
    return reads


def test_original_nested_backend_and_read_only_idle_owner_validation():
    values = {'account_id': ACCOUNT, 'region': REGION, 'environment': 'dev', 'enabled': True}
    assert t.check_variables('paid-worker-build', values, ACCOUNT, REGION, 'dev') == (
        'dev/modules/superplane/paid-worker-build/terraform.tfstate')
    assert len(check().calls) == 11


@pytest.mark.parametrize('operation,response,error', [
    ('get-role', {'Role': {'RoleId': 'AROAREPLACEMENT'}}, 'replaced or changed'),
    ('get-role', {'Role': {'RoleId': 'AROAORIGINAL', 'AssumeRolePolicyDocument': {'Statement': ['changed']},
        'PermissionsBoundary': {'PermissionsBoundaryArn': POLICY_ARN},
        'Tags': [{'Key': k, 'Value': v} for k, v in TAGS.items()]}}, 'replaced or changed'),
    ('list-attached-role-policies', {'AttachedPolicies': [{'PolicyArn': 'retained'}]}, 'additional consumers'),
    ('list-instance-profiles-for-role', {'InstanceProfiles': [{'InstanceProfileName': 'retained'}]}, 'additional consumers'),
    ('list-role-policies', {'PolicyNames': ['unrelated-policy']}, 'additional consumers'),
    ('get-role-policy', {'PolicyDocument': {'Statement': ['changed']}}, 'inline policy changed'),
    ('get-policy', {'Policy': {'PolicyId': 'ANPAREPLACEMENT'}}, 'boundary was replaced'),
    ('list-entities-for-policy', {'PolicyGroups': [], 'PolicyUsers': [], 'PolicyRoles': [{'RoleName': 'retained'}]}, 'retained consumers'),
    ('batch-get-builds', {'builds': [{'projectName': PROJECT, 'buildStatus': 'IN_PROGRESS'}]}, 'active or unresolved'),
    ('batch-get-builds', {'builds': [], 'buildsNotFound': ['missing']}, 'active or unresolved'),
])
def test_live_replacement_consumer_and_active_build_refuse_before_delete(operation, response, error):
    with pytest.raises(ValueError, match=error):
        check(overrides={operation: response})


def test_unknown_state_addresses_and_other_account_are_refused():
    state = fixtures()
    state['resources'][0]['name'] = 'retained'
    with pytest.raises(ValueError, match='Unfamiliar'):
        check(state)
    state = fixtures()
    state['resources'][0]['instances'][0]['attributes']['arn'] = 'arn:aws:logs:us-east-1:222233334444:log-group:other'
    with pytest.raises(ValueError, match='ownership/account'):
        check(state)


def test_boundary_does_not_accept_a_recreated_same_name_consumer():
    reads = Reads()

    def with_consumer(*args, **kwargs):
        if args[1] == 'list-entities-for-policy' and args[-1] == 'PermissionsBoundary':
            return {'PolicyGroups': [], 'PolicyUsers': [],
                    'PolicyRoles': [{'RoleName': ROLE, 'RoleId': 'AROAREPLACEMENT'}]}
        return reads(*args, **kwargs)

    with pytest.raises(ValueError, match='retained consumers'):
        t.check_paid_builder(SimpleNamespace(aws=with_consumer, instances=engine.instances),
                             fixtures(), ACCOUNT, REGION, 'dev')


def test_empty_original_builder_state_is_required_after_apply():
    calls = []

    def absent(*args, **kwargs):
        calls.append(args)
        return {'projects': []} if args[1] == 'batch-get-projects' else {'logGroups': []} if args[1] == 'describe-log-groups' else None

    t.verify_paid_builder_absent(SimpleNamespace(aws=absent, instances=engine.instances), fixtures())
    assert len(calls) == 5
    with pytest.raises(ValueError, match='project remains'):
        t.verify_paid_builder_absent(SimpleNamespace(aws=Reads(), instances=engine.instances),
                                    {'resources': [fixtures()['resources'][1]]})


def test_build_contract_is_bound_to_private_snapshot_digest(tmp_path):
    (tmp_path / 'main.tf').write_text('terraform {}')
    contract = tmp_path / 'paid-worker-project.json'
    contract.write_text('{"timeout":60}')
    original = t.source_digest(tmp_path)
    contract.write_text('{"timeout":120}')
    assert t.source_digest(tmp_path) != original
