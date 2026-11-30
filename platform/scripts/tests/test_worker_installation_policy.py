"""Automatic startup grants no general Terraform destruction/admission bypass."""
import copy
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('worker_policy', Path(__file__).parents[1] / 'upgrade-plan-policy.py')
policy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(policy)
ACCOUNT = '123456789012'
WORKER = f'{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-agent-runtime@sha256:' + 'a' * 64


def prepared(phase='configured'):
    receipt = dict(schema=1, mode='automatic-installation', account=ACCOUNT, region='us-east-1', environment='dev',
                   phase=phase, worker_image=WORKER, pause_started=True, initial_mode='prepared')
    variables = dict(aws_region='us-east-1', environment='dev', eks_cluster_name='adp-dev-eks-cluster',
                     gateway_namespace='adp-gateway', agent_image=WORKER, agent_authority_worker_image_digests=['sha256:' + 'a' * 64],
                     agent_authority_prepared=True, agent_authority_enabled=True, agent_authority_legacy_workers_drained=True,
                     agent_legacy_worker_admin_retired=True, agent_task_source_isolation_confirmed=False,
                     agent_authority_runtime_ready=phase == 'admitting', agent_worker_admission_paused=phase != 'admitting')
    plan = {'variables': {k: {'value': v} for k, v in variables.items()}, 'resource_changes': []}
    return plan, receipt


@pytest.mark.parametrize('phase', ['prepared', 'configured', 'verified', 'admitting'])
def test_exact_automatic_plan_without_customer_source_is_allowed(phase):
    plan, receipt = prepared(phase)
    assert policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt)
    assert not policy.evaluate(plan, 'webhook-ingress', ACCOUNT, installation=receipt)['protected']


@pytest.mark.parametrize('key,value', [
    ('agent_worker_admission_paused', False), ('agent_authority_runtime_ready', True),
    ('agent_task_source_isolation_confirmed', True), ('agent_authority_legacy_workers_drained', False),
    ('agent_image', WORKER.replace('a' * 64, 'b' * 64)), ('aws_region', 'us-west-2'),
])
def test_unverified_or_different_plan_cannot_use_installer_receipt(key, value):
    plan, receipt = prepared()
    plan['variables'][key]['value'] = value
    assert 'automatic worker installation bindings' in policy.evaluate(
        plan, 'webhook-ingress', ACCOUNT, installation=receipt)['protected']


def test_wrong_target_and_unrelated_deletion_remain_blocked():
    plan, receipt = prepared()
    assert not policy.worker_installation_plan(plan, 'webhook-ingress', '999999999999', receipt)
    plan['resource_changes'] = [{
        'address': 'aws_s3_bucket.unrelated', 'type': 'aws_s3_bucket',
        'change': {'actions': ['delete'], 'before': {'bucket': 'retained-data'}, 'after': None},
    }]
    assert policy.evaluate(plan, 'webhook-ingress', ACCOUNT, installation=receipt)['blocked'] == ['aws_s3_bucket.unrelated']


def test_operator_pause_cannot_be_reopened_by_admitting_stage():
    plan, receipt = prepared('admitting')
    receipt['initial_mode'] = 'maintenance'
    assert not policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt)
    plan['variables']['agent_worker_admission_paused']['value'] = True
    assert policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt)


def test_valid_pause_never_authorizes_protected_identity_downgrade():
    plan, receipt = prepared()
    plan['resource_changes'] = [{
        'address': 'terraform_data.worker_security_rollout', 'type': 'terraform_data',
        'change': {'actions': ['update'], 'before': {'input': {'active': True, 'paused': False}},
                   'after': {'input': {'active': True, 'paused': True}}},
    }]
    assert not policy.evaluate(plan, 'webhook-ingress', ACCOUNT, installation=receipt)['protected']
    altered = copy.deepcopy(plan)
    altered['resource_changes'][0]['change']['after']['input']['active'] = False
    assert 'terraform_data.worker_security_rollout' in policy.evaluate(
        altered, 'webhook-ingress', ACCOUNT, installation=receipt)['protected']


@pytest.mark.parametrize('change', [None, 'public', 'missing_proof', 'workers_not_ready', 'different_bucket', 'unverified_task'])
def test_internal_admission_requires_completed_workers_and_exact_journal_evidence(change):
    plan, receipt = prepared('admitting')
    receipt['phase'] = 'ready'
    receipt['human_tasks'] = dict(selected=True, declared_selection=True, phase='admitting',
        bindings={'bucket': 'owned-artifacts'}, original_webhook={}, runtime_checks=['verified'], model_proof={'status': 'ready'})
    plan['variables'].update({key: {'value': value} for key, value in dict(
        internal_human_tasks_enabled=True, internal_human_tasks_admission_ready=True,
        internal_task_artifact_bucket_name='owned-artifacts', task_api_worker_enabled=True,
        task_api_recovery_enabled=True, task_api_admission_enabled=False, task_api_human_enabled=False).items()})
    if change == 'public':
        plan['variables']['task_api_admission_enabled']['value'] = True
    elif change == 'missing_proof':
        receipt['human_tasks']['model_proof'] = {'status': 'incomplete'}
    elif change == 'workers_not_ready':
        receipt['phase'] = 'admitting'
    elif change == 'different_bucket':
        plan['variables']['internal_task_artifact_bucket_name']['value'] = 'foreign'
    elif change == 'unverified_task':
        receipt['human_tasks']['phase'] = 'prepared'
    assert policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt) is (change is None)


def test_early_preparation_cannot_open_internal_admission():
    plan, receipt = prepared('prepared')
    receipt['human_tasks'] = dict(selected=True, phase='selected')
    plan['variables']['internal_human_tasks_enabled'] = {'value': True}
    plan['variables']['internal_human_tasks_admission_ready'] = {'value': True}
    assert not policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt)
    plan['variables']['internal_human_tasks_admission_ready']['value'] = False
    assert policy.worker_installation_plan(plan, 'webhook-ingress', ACCOUNT, receipt)
