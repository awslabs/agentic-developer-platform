"""Default human Tasks require real owners, consumers and admission-last evidence."""
import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import internal_tasks as tasks
import worker_installation as installation

ACCOUNT = '123456789012'
REGION = 'us-east-1'
WORKER = f'{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-agent-runtime@sha256:' + 'a' * 64
GATEWAY = f'{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-gateway@sha256:' + 'b' * 64


def resource(kind, logical_name, **attrs):
    return {'mode': 'managed', 'type': kind, 'name': logical_name, 'instances': [{'attributes': attrs}]}


def state(lineage, saved=None, rows=None):
    return {'lineage': lineage, 'serial': 7, 'outputs': {'release_configuration': {'value': saved or {}}}, 'resources': rows or []}


@pytest.mark.parametrize('webhook,gateway,options,selected,reason', [
    ({}, {}, {'fresh': True}, True, 'fresh_default'),
    ({}, {}, {}, True, 'legacy_unconfigured_default'),
    ({'task_api_worker_enabled': False}, {'task_api_flags': {'admission': False, 'worker': False}}, {}, True, 'legacy_unconfigured_default'),
    ({}, {}, {'explicit': False}, False, 'explicit_disabled'),
    ({tasks.SELECTION: False}, {}, {'explicit': True}, False, 'explicit_disabled'),
    ({tasks.SELECTION: True}, {}, {}, True, 'retained_selection'),
    ({tasks.SELECTION: True}, {}, {'maintenance': True}, False, 'worker_maintenance'),
    ({'task_api_worker_enabled': True}, {}, {}, False, 'existing_task_configuration'),
    ({}, {'task_api_prerequisites_enabled': True, 'task_api_flags': {'admission': False}}, {}, False, 'existing_task_configuration'),
    ({}, {'task_api_runtime_bindings': {'queue_url': 'retained'}}, {}, False, 'existing_task_configuration'),
    ({}, {'task_api_runtime_bindings': {'worker_service_account': 'agent-scaledjob-sa', 'queue_url': ''}}, {}, True, 'legacy_unconfigured_default'),
])
def test_fresh_and_legacy_defaults_preserve_explicit_configured_holds(webhook, gateway, options, selected, reason):
    assert tasks.choose(webhook, gateway, **options) == (selected, reason)


def test_existing_open_admission_is_recorded_for_canonical_close_before_pause(tmp_path):
    overlay = Mock()
    record = {'fresh': False, 'initial_mode': 'serving'}
    tasks.select(overlay, tmp_path, record,
                 state('webhook', {tasks.SELECTION: True, tasks.READY: True}), state('gateway'))
    assert record['human_tasks']['original_webhook'][tasks.READY] is True
    assert overlay.call_args.args[2] == {tasks.SELECTION: True, tasks.READY: False}


@pytest.fixture
def runtime(tmp_path):
    record = dict(account=ACCOUNT, region=REGION, environment='dev', source_sha='c' * 40,
                  phase='ready', fresh=True, worker_image=WORKER, gateway_image=GATEWAY,
                  state_lineage='webhook-owner', scaledjob_uid='worker-uid',
                  human_tasks={'selected': True, 'phase': 'selected'})
    queue = 'adp-dev-agent-submit.fifo'
    key = f'arn:aws:kms:{REGION}:{ACCOUNT}:key/owned-key'
    webhook = state('webhook-owner', {}, [
        resource('aws_dynamodb_table', name, name='adp-dev-' + name.replace('_', '-'),
                 arn=f'arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/adp-dev-' + name.replace('_', '-'))
        for name in ('webhook_events', 'agent_authority')])
    webhook['resources'] += [
        resource('aws_kms_key', 'dynamodb', arn=key),
        resource('aws_sqs_queue', 'agent_submit', name=queue, arn=f'arn:aws:sqs:{REGION}:{ACCOUNT}:{queue}',
                 url=f'https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/{queue}'),
        resource('aws_iam_role', 'lambda_execution', arn=f'arn:aws:iam::{ACCOUNT}:role/owned-lambda'),
    ]
    factory = state('factory-owner', {}, [resource('aws_s3_bucket', 'chat_artifacts', bucket='owned-artifacts', arn='arn:aws:s3:::owned-artifacts')])
    gateway = state('gateway-owner', {'task_api_flags': {'admission': False},
                                      'task_api_runtime_bindings': {'validation_table_name': 'existing-validation'}})
    snapshots = {'webhook-ingress': webhook, 'agent-factory': factory, 'gateway': gateway}
    installation.save(tmp_path, record)
    owner = SimpleNamespace(read=installation.read, save=installation.save, overlay=installation.overlay,
                            identity=Mock(), snapshot=Mock(side_effect=lambda directory, rec, module: copy.deepcopy(snapshots[module])),
                            aws=Mock(), kube=Mock(), workers=SimpleNamespace(command=Mock(), scaledjob=Mock()))
    return SimpleNamespace(directory=tmp_path, record=record, owner=owner, snapshots=snapshots)


def test_preparation_uses_original_backends_and_keeps_admission_closed(runtime):
    tasks.prepare(runtime.owner, runtime.directory)
    actual = installation.read(runtime.directory)
    assert actual['human_tasks']['state_lineages'] == {'webhook-ingress': 'webhook-owner', 'agent-factory': 'factory-owner', 'gateway': 'gateway-owner'}
    gateway = json.loads((runtime.directory / 'worker-installation-gateway.tfvars.json').read_text())
    webhook = json.loads((runtime.directory / 'worker-installation-webhook-ingress.tfvars.json').read_text())
    assert gateway['task_api_flags'] == dict(admission=False, read=True, worker=True, recovery=True)
    assert gateway['task_api_runtime_bindings']['validation_table_name'] == 'existing-validation'
    assert gateway['task_api_runtime_bindings']['worker_service_account'] == 'agent-authority-worker-sa'
    assert gateway['task_api_artifact_bucket_name'] == 'owned-artifacts'
    assert webhook[tasks.READY] is False
    assert 'task_api_admission_enabled' not in webhook and 'task_api_human_enabled' not in webhook
    assert not any(key in gateway for key in ('enable_task_api_route', 'create_test_users', 'feature_agent_control_enabled'))
    runtime.owner.aws.assert_not_called()


@pytest.mark.parametrize('change', ['foreign_table', 'foreign_queue', 'foreign_key', 'foreign_producer', 'duplicate_bucket', 'lineage'])
def test_preparation_refuses_foreign_or_changed_owners(runtime, change):
    tasks.prepare(runtime.owner, runtime.directory)
    webhook = runtime.snapshots['webhook-ingress']
    if change == 'foreign_table':
        webhook['resources'][0]['instances'][0]['attributes']['arn'] = 'arn:aws:dynamodb:us-east-1:999999999999:table/foreign'
    elif change == 'foreign_queue':
        webhook['resources'][3]['instances'][0]['attributes']['url'] = 'https://sqs.us-east-1.amazonaws.com/999999999999/foreign'
    elif change == 'foreign_key':
        webhook['resources'][2]['instances'][0]['attributes']['arn'] = 'arn:aws:kms:us-west-2:123456789012:key/other'
    elif change == 'foreign_producer':
        webhook['resources'][4]['instances'][0]['attributes']['arn'] = 'arn:aws:iam::999999999999:role/foreign'
    elif change == 'duplicate_bucket':
        runtime.snapshots['agent-factory']['resources'] *= 2
    else:
        webhook['lineage'] = 'replacement'
    with pytest.raises(ValueError):
        tasks.prepare(runtime.owner, runtime.directory)


def test_admission_requires_exact_model_proof_and_records_uncertainty_first(runtime, monkeypatch):
    tasks.prepare(runtime.owner, runtime.directory)
    monkeypatch.setattr(tasks, 'verify', lambda owner, directory: installation.read(directory))
    with pytest.raises(ValueError, match='model proof'):
        tasks.admit(runtime.owner, runtime.directory)
    record = installation.read(runtime.directory)
    record['human_tasks']['model_proof'] = {'status': 'ready'}
    installation.save(runtime.directory, record)
    old_overlay = runtime.owner.overlay
    phases = []
    def overlay(*args):
        phases.append(installation.read(runtime.directory)['human_tasks']['phase'])
        old_overlay(*args)
    runtime.owner.overlay = overlay
    tasks.admit(runtime.owner, runtime.directory)
    assert phases == ['admitting', 'admitting']
    assert json.loads((runtime.directory / 'worker-installation-webhook-ingress.tfvars.json').read_text())[tasks.READY] is True


@pytest.mark.parametrize('phase', ['admitting', 'ready', 'failed_admission_uncertain', 'draining'])
def test_failed_activation_keeps_verified_consumers_instead_of_stranding_tasks(runtime, monkeypatch, phase):
    record = installation.read(runtime.directory)
    record['pause_started'] = True
    record['human_tasks']['phase'] = phase
    installation.save(runtime.directory, record)
    monkeypatch.setattr(installation, 'identity', Mock())
    pause = Mock(side_effect=AssertionError('Must not pause accepted Task consumers'))
    monkeypatch.setattr(installation, 'kube', pause)
    monkeypatch.setattr(installation, 'sync_engine', pause)
    monkeypatch.setattr(installation.workers, 'scaledjob', pause)
    installation.fail_closed(runtime.directory)
    actual = installation.read(runtime.directory)
    assert actual['human_tasks']['phase'] == ('draining' if phase == 'draining' else 'failed_admission_uncertain')
    assert actual['failure_disposition'] == 'retain_compatible_consumers_pending_original_owner_admission_close'
    pause.assert_not_called()


def gateway_pod(name):
    return {'metadata': {'name': name}, 'spec': {'containers': [{'name': 'bedrockgateway', 'image': GATEWAY}]},
            'status': {'containerStatuses': [{'name': 'bedrockgateway', 'ready': True, 'imageID': GATEWAY}]}}


@pytest.mark.parametrize('change', [None, 'old_image', 'unready', 'extra_replica', 'process_flag'])
def test_every_gateway_replica_must_run_exact_verified_runtime(runtime, change):
    pods = [gateway_pod('one'), gateway_pod('two')]
    if change == 'old_image':
        pods[1]['status']['containerStatuses'][0]['imageID'] = WORKER
    elif change == 'unready':
        pods[1]['status']['containerStatuses'][0]['ready'] = False
    elif change == 'extra_replica':
        pods.append(gateway_pod('old'))
    elif change == 'process_flag':
        runtime.owner.workers.command.side_effect = ValueError('Task runtime bindings differ')
    runtime.owner.kube.side_effect = [
        {'spec': {'replicas': 2}, 'metadata': {'generation': 10},
         'status': {'observedGeneration': 10, 'updatedReplicas': 2, 'availableReplicas': 2}}, {'items': pods}]
    if change:
        with pytest.raises(ValueError):
            tasks.gateway_pods(runtime.owner, runtime.record, {'ADP_TASK_API_ADMISSION_ENABLED': 'false'})
    else:
        tasks.gateway_pods(runtime.owner, runtime.record, {'ADP_TASK_API_ADMISSION_ENABLED': 'false'})
        assert runtime.owner.workers.command.call_count == 2


@pytest.mark.parametrize('selected,phase,allowed', [(True, 'ready', True), (True, 'admitting', False),
                                                  (False, 'held', True), (True, 'failed_admission_uncertain', False)])
def test_engine_hold_waits_for_task_readiness_or_preserved_hold(runtime, monkeypatch, selected, phase, allowed):
    monkeypatch.setenv('ACCOUNT_ID', ACCOUNT)
    record = installation.read(runtime.directory)
    record['human_tasks'].update(selected=selected, phase=phase)
    installation.save(runtime.directory, record)
    if allowed:
        tasks.engine_ready(runtime.owner, runtime.directory)
    else:
        with pytest.raises(ValueError):
            tasks.engine_ready(runtime.owner, runtime.directory)


def test_fresh_probe_destination_is_bound_after_current_gateway_migrations(runtime):
    tasks.prepare(runtime.owner, runtime.directory)
    gateway = runtime.snapshots['gateway']
    gateway['outputs']['release_configuration']['value']['model_probe_enabled'] = True
    runtime.owner.aws.return_value = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/operator/session'}
    runtime.owner.kube.return_value = {'metadata': {'generation': 2}, 'spec': {'replicas': 2,
        'template': {'spec': {'containers': [{'name': 'bedrockgateway', 'image': GATEWAY}]}}},
        'status': {'observedGeneration': 2, 'updatedReplicas': 2, 'availableReplicas': 2}}
    result = {'destination_id': 'owned-platform-destination', 'account_id': ACCOUNT, 'region': REGION,
              'role_arn': f'arn:aws:iam::{ACCOUNT}:role/ADP-Agent-dev-pmm-platform-probe',
              'external_id': 'adp-platform:owned-platform-destination', 'routing_ready': False,
              'qualification_required': True}
    runtime.owner.workers.command.return_value = json.dumps(result)
    tasks.prepare_destination(runtime.owner, runtime.directory)
    args = runtime.owner.workers.command.call_args.args
    assert '--operator-arn' in args and '--source-sha' in args
    assert 'src.admin.persona_models.prepare_installer_probe_destination' in args
    overlay = json.loads((runtime.directory / 'worker-installation-gateway.tfvars.json').read_text())
    assert overlay['persona_model_probe_destination_enabled'] is True
    assert overlay['persona_model_probe_external_id'] == result['external_id']
    assert 'model_probe_budget_usd_per_cycle' not in overlay
    assert installation.read(runtime.directory)['human_tasks']['probe_destination']['routing_ready'] is False


def test_explicit_destination_hold_is_preserved_without_calling_setup(runtime):
    tasks.prepare(runtime.owner, runtime.directory)
    record = installation.read(runtime.directory)
    record['human_tasks']['original_probe_destination_enabled'] = False
    installation.save(runtime.directory, record)
    tasks.prepare_destination(runtime.owner, runtime.directory)
    runtime.owner.aws.assert_not_called()
    runtime.owner.workers.command.assert_not_called()
    assert installation.read(runtime.directory)['human_tasks']['probe_destination']['status'] == 'held'


@pytest.mark.parametrize('broken', [None, 'index', 'encryption', 'public_bucket', 'queue', 'policy', 'attachment', 'recovery', 'adapter'])
def test_real_storage_and_recovery_readback_are_required(runtime, broken):
    tasks.prepare(runtime.owner, runtime.directory)
    record = installation.read(runtime.directory)
    b = record['human_tasks']['bindings']
    policy = {'Version': '2012-10-17', 'Statement': []}
    policy_arn = f'arn:aws:iam::{ACCOUNT}:policy/task-api'
    gateway = state('gateway-owner', {}, [resource('aws_iam_policy', 'gateway_task_api', arn=policy_arn, policy=json.dumps(policy)),
            resource('aws_iam_role_policy_attachment', 'gateway_task_api', role='gateway-service', policy_arn=policy_arn)])
    rule_arn = f'arn:aws:events:{REGION}:{ACCOUNT}:rule/task-recovery'
    function_arn = f'arn:aws:lambda:{REGION}:{ACCOUNT}:function:webhook:task-recovery'
    webhook = state('webhook-owner', {}, [
        resource('aws_cloudwatch_event_rule', 'task_recovery', name='task-recovery', arn=rule_arn),
        resource('aws_cloudwatch_event_target', 'task_recovery', arn=function_arn, target_id='task-recovery-alias'),
        resource('aws_lambda_alias', 'task_recovery', name='task-recovery', function_name='webhook'),
        resource('aws_iam_role_policy', 'lambda_task_adapters', role='webhook', name='task-adapters', policy=json.dumps(policy))])
    def aws(region, service, operation, *args):
        assert region == REGION
        if service == 'dynamodb':
            table = {'TableArn': f'arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/' + args[1], 'TableStatus': 'ACTIVE',
                     'SSEDescription': {'Status': 'ENABLED', 'KMSMasterKeyArn': b['kms_key_arn']},
                     'GlobalSecondaryIndexes': [{'IndexName': 'task-work-index', 'IndexStatus': 'ACTIVE',
                         'KeySchema': [{'AttributeName': 'task_work_shard', 'KeyType': 'HASH'}, {'AttributeName': 'task_due', 'KeyType': 'RANGE'}]}]}
            if broken == 'index':
                table['GlobalSecondaryIndexes'][0]['IndexStatus'] = 'CREATING'
            if broken == 'encryption':
                table['SSEDescription']['KMSMasterKeyArn'] = 'foreign'
            return {'Table': table}
        if operation == 'get-public-access-block':
            assert args[-2:] == ('--expected-bucket-owner', ACCOUNT)
            return {'PublicAccessBlockConfiguration': {key: broken != 'public_bucket' for key in
                    ('BlockPublicAcls', 'IgnorePublicAcls', 'BlockPublicPolicy', 'RestrictPublicBuckets')}}
        if operation == 'get-bucket-encryption':
            return {'ServerSideEncryptionConfiguration': {'Rules': [{'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}]}}
        if service == 'sqs':
            return {'Attributes': {'QueueArn': 'foreign' if broken == 'queue' else b['queue_arn'], 'FifoQueue': 'true', 'SqsManagedSseEnabled': 'true'}}
        if operation == 'get-policy':
            return {'Policy': {'DefaultVersionId': 'v1'}}
        if operation == 'get-policy-version':
            return {'PolicyVersion': {'Document': {} if broken == 'policy' else policy}}
        if operation == 'list-attached-role-policies':
            return {'AttachedPolicies': [] if broken == 'attachment' else [{'PolicyArn': policy_arn}]}
        if operation == 'describe-rule':
            return {'Arn': rule_arn, 'State': 'DISABLED' if broken == 'recovery' else 'ENABLED'}
        if operation == 'list-targets-by-rule':
            return {'Targets': [{'Arn': function_arn, 'Id': 'task-recovery-alias'}]}
        if service == 'lambda':
            return {'State': 'Active', 'LastUpdateStatus': 'Successful', 'Environment': {'Variables': {'ADP_TASK_API_RECOVERY_ENABLED': 'true'}}}
        if operation == 'get-role-policy':
            return {'PolicyDocument': {} if broken == 'adapter' else policy}
        raise AssertionError((service, operation))
    runtime.owner.aws.side_effect = aws
    if broken:
        with pytest.raises(ValueError):
            tasks.verify_storage(runtime.owner, record, webhook, gateway)
    else:
        tasks.verify_storage(runtime.owner, record, webhook, gateway)


def test_accepted_work_scan_is_strong_count_only_and_paginates(runtime):
    cursor = {'event_id': {'S': 'cursor'}, 'arrived_at': {'S': 'META'}}
    runtime.owner.aws.side_effect = [{'Count': 0, 'LastEvaluatedKey': cursor}, {'Count': 1}]
    assert tasks.nonterminal_tasks(runtime.owner, runtime.record, 'owned-request-table', tasks.time.monotonic() + 100) == 1
    calls = [call.args for call in runtime.owner.aws.call_args_list]
    assert all('--consistent-read' in args and '--no-paginate' in args and args[args.index('--select') + 1] == 'COUNT' for args in calls)
    assert '--exclusive-start-key' in calls[1]
    assert 'IndexName' not in str(calls) and 'scan' in calls[0]


def test_scan_limit_refuses_instead_of_treating_an_unread_page_as_empty(runtime):
    runtime.owner.aws.side_effect = [
        {'Count': 0, 'LastEvaluatedKey': {'event_id': {'S': str(i)}, 'arrived_at': {'S': 'META'}}} for i in range(100)]
    with pytest.raises(ValueError, match='100 pages'):
        tasks.nonterminal_tasks(runtime.owner, runtime.record, 'owned', tasks.time.monotonic() + 100)
    assert runtime.owner.aws.call_count == 100


@pytest.mark.parametrize('selected', [True, False])
def test_durable_acceptance_drains_before_pause_even_when_explicitly_disabling(runtime, monkeypatch, selected):
    tasks.prepare(runtime.owner, runtime.directory)
    record = installation.read(runtime.directory)
    record['human_tasks'].update(selected=selected, phase='draining', drain_required=True)
    clock = {'now': 0, 'scans': 0}
    monkeypatch.setattr(tasks.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(tasks.time, 'sleep', lambda seconds: clock.update(now=clock['now'] + seconds))
    def aws(region, service, operation, *args):
        if operation == 'describe-table':
            return {'Table': {'TableArn': f'arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/' + args[1], 'TableStatus': 'ACTIVE'}}
        assert operation == 'scan'
        clock['scans'] += 1
        # SQS is empty throughout: the first accepted Task has not published.
        return {'Count': 1 if clock['scans'] == 1 else 0}
    runtime.owner.aws.side_effect = aws
    runtime.owner.workers.check_queue = Mock()
    runtime.owner.workers.check_drained = Mock()
    tasks.drain(runtime.owner, runtime.directory, record)
    assert clock['now'] >= 70 and clock['scans'] >= 8
    assert record['human_tasks']['drain']['status'] == 'drained'
    assert runtime.owner.workers.check_queue.call_count == clock['scans'] - 1
    runtime.owner.kube.assert_not_called()
    runtime.owner.workers.command.assert_not_called()


def test_pending_accepted_task_timeout_preserves_consumers(runtime, monkeypatch):
    tasks.prepare(runtime.owner, runtime.directory)
    record = installation.read(runtime.directory)
    record['human_tasks'].update(selected=False, phase='draining', drain_required=True)
    clock = {'now': 0}
    monkeypatch.setattr(tasks.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(tasks.time, 'sleep', lambda seconds: clock.update(now=clock['now'] + seconds))
    runtime.owner.aws.side_effect = lambda region, service, operation, *args: (
        {'Table': {'TableArn': f'arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/' + args[1], 'TableStatus': 'ACTIVE'}}
        if operation == 'describe-table' else {'Count': 1})
    runtime.owner.workers.check_queue = Mock()
    runtime.owner.workers.check_drained = Mock()
    with pytest.raises(ValueError, match='600 seconds'):
        tasks.drain(runtime.owner, runtime.directory, record)
    assert clock['now'] == 600 and record['human_tasks']['phase'] == 'draining'
    runtime.owner.workers.check_queue.assert_not_called()
    runtime.owner.kube.assert_not_called()


def test_failure_during_disabled_prior_runtime_close_keeps_consumers(runtime, monkeypatch):
    record = installation.read(runtime.directory)
    record['pause_started'] = True
    record['human_tasks'].update(selected=False, phase='held', close_in_progress=True, drain_required=True, drain={'status': 'pending'})
    installation.save(runtime.directory, record)
    monkeypatch.setattr(installation, 'identity', Mock())
    pause = Mock(side_effect=AssertionError('Cannot strand accepted work on disable'))
    monkeypatch.setattr(installation, 'kube', pause)
    monkeypatch.setattr(installation.workers, 'scaledjob', pause)
    installation.fail_closed(runtime.directory)
    pause.assert_not_called()
