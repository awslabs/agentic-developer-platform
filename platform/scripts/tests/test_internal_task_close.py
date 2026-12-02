"""Intake closes only through a bound original-owner plan, before worker pause."""
import copy
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('internal_task_close_under_test', SCRIPTS / 'internal_task_close.py')
close = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(close)
SHA = 'a' * 64
WORKER = '123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-agent-runtime@sha256:' + 'b' * 64


def fixture(opened=True):
    data = {name: str(opened).lower() for name in close.FLAGS}
    data.update(ADP_TASK_API_HUMAN_ENABLED='true', ADP_TASK_API_WORKER_ENABLED='true',
                ADP_TASK_API_RECOVERY_ENABLED='true', AGENT_WORKER_IMAGE_DIGESTS='sha256:' + 'b' * 64)
    config = {'id': 'adp-gateway/adp-worker-authority-config', 'data': data, 'binary_data': {}, 'immutable': False,
              'metadata': [{'name': 'adp-worker-authority-config', 'namespace': 'adp-gateway', 'uid': 'config-uid',
                            'labels': {}, 'annotations': {}, 'generation': 0, 'resource_version': '1'}]}
    carrier = {'id': 'carrier-id', 'input': None,
               'triggers_replace': {'configuration': close.config_hash(data), 'marker_version': 'retained-marker', 'rollout_script': SHA}}
    original = {'lineage': 'webhook-lineage', 'serial': 4,
                'outputs': {'release_configuration': {'value': {close.READY: opened, 'internal_human_tasks_enabled': True,
                            'task_api_admission_enabled': False, 'task_api_human_enabled': False,
                            'agent_authority_worker_image_digests': ['sha256:' + 'b' * 64],
                            'task_api_worker_enabled': True, 'agent_worker_admission_paused': False}}},
                'resources': [{'mode': 'managed', 'type': kind, 'name': name, 'instances': [{'index_key': 0, 'attributes': value}]}
                              for kind, name, value in [('kubernetes_config_map', 'worker_gateway', config),
                                                        ('terraform_data', 'worker_gateway_rollout', carrier)]]}
    expected = dict(data, **dict.fromkeys(close.FLAGS, 'false'))
    after_config = copy.deepcopy(config)
    after_config['data'] = expected
    after_config['metadata'][0]['resource_version'] = None
    after_carrier = copy.deepcopy(carrier)
    after_carrier['id'] = None
    after_carrier['triggers_replace']['configuration'] = close.config_hash(expected)
    plan = {'errored': False, 'variables': {close.READY: {'value': False}}, 'resource_changes': [
        {'address': close.CONFIG, 'type': 'kubernetes_config_map', 'change': {'actions': ['update'] if opened else ['no-op'],
         'before': config, 'after': after_config, 'after_unknown': {'metadata': [{'resource_version': True}]}}},
        {'address': close.ROLLOUT, 'type': 'terraform_data', 'change': {'actions': ['delete', 'create'],
         'before': carrier, 'after': after_carrier, 'after_unknown': {'id': True}}},
        {'address': 'aws_iam_role.retained', 'type': 'aws_iam_role', 'change': {'actions': ['no-op'], 'before': {}, 'after': {}}},
    ]}
    return original, plan, data


def test_only_intake_and_create_only_restart_carrier_are_admitted():
    original, plan, data = fixture()
    assert close.validate_plan(plan, original=original, live_data=data, rollout_sha=SHA) == [
        {'address': close.CONFIG, 'actions': ['update']}, {'address': close.ROLLOUT, 'actions': ['delete', 'create']}]


def output_plan(original):
    before = copy.deepcopy(close.settings(original))
    return {'errored': False, 'complete': True, 'variables': {close.READY: {'value': False}},
            'output_changes': {'release_configuration': {'actions': ['update'], 'before': before,
                                'after': dict(before, **{close.READY: False}), 'after_unknown': False}}}


def test_output_reconciliation_accepts_only_the_known_retained_intake_change():
    original, _, _ = fixture()
    close.validate_output_refresh(output_plan(original), original=original)


@pytest.mark.parametrize('mutation', ['resource', 'drift', 'other_output', 'setting', 'unknown', 'missing',
                                     'before', 'open', 'deferred', 'incomplete', 'errored', 'check_unknown', 'check_fail'])
def test_output_reconciliation_never_adopts_other_changes(mutation):
    original, _, _ = fixture()
    plan = output_plan(original)
    change = plan['output_changes']['release_configuration']
    if mutation in ('resource', 'drift'):
        plan['resource_changes' if mutation == 'resource' else 'resource_drift'] = [
            {'address': 'aws_iam_role.retained', 'change': {'actions': ['update']}}]
    elif mutation == 'other_output':
        plan['output_changes']['another'] = {'actions': ['update'], 'before': 'old', 'after': 'new'}
    elif mutation == 'setting':
        change['after']['task_api_worker_enabled'] = False
    elif mutation == 'unknown':
        change['after_unknown'] = {close.READY: True}
    elif mutation == 'missing':
        plan['output_changes'] = {}
    elif mutation == 'before':
        change['before'][close.READY] = False
    elif mutation == 'open':
        plan['variables'][close.READY]['value'] = True
    elif mutation == 'deferred':
        plan['deferred_changes'] = [{'reason': 'unknown'}]
    elif mutation == 'errored':
        plan['errored'] = True
    elif mutation.startswith('check_'):
        plan['checks'] = [{'status': mutation.removeprefix('check_')}]
    else:
        plan['complete'] = False
    with pytest.raises(ValueError):
        close.validate_output_refresh(plan, original=original)


@pytest.mark.parametrize('mutation', ['iam', 'consumer', 'metadata', 'worker_flag', 'human_flag', 'marker', 'delete', 'unknown', 'import', 'move', 'identity', 'open', 'deferred'])
def test_rejects_unrelated_mutations_and_unknown_admission(mutation):
    original, plan, data = fixture()
    config, carrier = plan['resource_changes'][:2]
    if mutation in ('iam', 'consumer'):
        plan['resource_changes'].append({'address': 'aws_iam_policy.other' if mutation == 'iam' else 'kubernetes_manifest.scaledjob',
             'type': 'aws_iam_policy' if mutation == 'iam' else 'kubernetes_manifest', 'change': {'actions': ['update'], 'before': {}, 'after': {}}})
    elif mutation == 'metadata':
        config['change']['after']['metadata'][0]['labels'] = {'new': 'label'}
    elif mutation == 'worker_flag':
        config['change']['after']['data']['ADP_TASK_API_WORKER_ENABLED'] = 'false'
    elif mutation == 'human_flag':
        config['change']['after']['data']['ADP_TASK_API_HUMAN_ENABLED'] = 'false'
    elif mutation == 'marker':
        carrier['change']['after']['triggers_replace']['marker_version'] = 'replaced-signing-key'
    elif mutation == 'delete':
        carrier['change']['actions'] = ['delete']
    elif mutation == 'unknown':
        config['change']['after_unknown']['data'] = True
    elif mutation == 'import':
        config['change']['importing'] = {'id': 'foreign'}
    elif mutation == 'move':
        config['previous_address'] = 'kubernetes_config_map.other'
    elif mutation == 'identity':
        config['change']['after']['metadata'][0]['uid'] = 'new-uid'
    elif mutation == 'open':
        plan['variables'][close.READY]['value'] = True
    else:
        plan['deferred_changes'] = [{'reason': 'unknown'}]
    with pytest.raises(ValueError):
        close.validate_plan(plan, original=original, live_data=data, rollout_sha=SHA)


def test_canonical_source_excludes_destroy_provisioners():
    owner = SimpleNamespace(ROOT=SCRIPTS.parents[1], identity=Mock(), workers=SimpleNamespace(command=Mock(return_value='')))
    proof = close.source_fence(owner, {})
    assert len(proof['rollout']) == 64


@pytest.fixture
def execution(tmp_path, monkeypatch):
    original, plan, data = fixture()
    gateway = {'lineage': 'gateway-lineage', 'serial': 9}
    record = {'account': '123456789012', 'region': 'us-east-1', 'environment': 'dev', 'source_sha': 'a' * 40,
              'state_lineage': original['lineage'], 'scaledjob_uid': 'worker-uid', 'fresh': False,
              'human_tasks': {'selected': True, 'phase': 'ready'}}
    baseline = {'consumer': {'uid': 'worker-uid', 'spec': {'jobTargetRef': {'template': {'spec': {
                    'containers': [{'name': 'agent-worker', 'image': WORKER}]}}}}, 'annotations': {}},
                'gateway_uid': 'gateway-uid', 'gateway_spec': {'image': 'retained'}, 'gateway_image': 'retained',
                'other_environment': {'ADP_TASK_API_WORKER_ENABLED': 'true'}, 'admission': [{name: 'true' for name in close.FLAGS}]}
    current = copy.deepcopy(original)
    control = {'applied': False, 'commands': [], 'plan': plan, 'current': current, 'runtime': baseline, 'before_apply': None,
               'stale_output': False, 'output_applied': False, 'output_plan': None, 'before_output_apply': None}
    owner = SimpleNamespace(ROOT=tmp_path / 'source', identity=Mock(), save=Mock(), overlay=Mock(),
                            snapshot=lambda directory, record, module='webhook-ingress': copy.deepcopy(gateway if module == 'gateway' else current),
                            kube=Mock(return_value={'metadata': {'uid': 'config-uid'}, 'data': data}))
    monkeypatch.setattr(close, 'source_fence', lambda *args: {'rollout': SHA, 'config': SHA, 'helper': SHA})
    monkeypatch.setattr(close, 'wait_terminating', lambda *args: None)
    def runtime(*args):
        value = copy.deepcopy(control['runtime'])
        if control['applied']:
            value['admission'] = [{name: 'false' for name in close.FLAGS}]
        return value
    monkeypatch.setattr(close, 'runtime', runtime)
    def run(argv, **kwargs):
        control['commands'].append(argv)
        operation = argv[1]
        if operation == 'state':
            return json.dumps(current)
        if operation == 'plan':
            Path(next(value.removeprefix('-out=') for value in argv if value.startswith('-out='))).write_bytes(b'bound-plan')
            if '-refresh-only' in argv and control['output_plan'] is None:
                control['output_plan'] = output_plan(current)
        if operation == 'show':
            if Path(argv[-1]).name == 'close-output.tfplan':
                if control['before_output_apply']:
                    control['before_output_apply']()
                return json.dumps(control['output_plan'])
            if control['before_apply']:
                control['before_apply']()
            return json.dumps(control['plan'])
        if operation == 'apply':
            if Path(argv[-1]).name == 'close-output.tfplan':
                control['output_applied'] = True
                current['serial'] += 1
                current['outputs']['release_configuration']['value'][close.READY] = False
                return ''
            control['applied'] = True
            current['serial'] += 1
            if not control['stale_output']:
                current['outputs']['release_configuration']['value'][close.READY] = False
            close.owned(current, 'kubernetes_config_map', 'worker_gateway')['data'] = dict(data, **dict.fromkeys(close.FLAGS, 'false'))
        return ''
    monkeypatch.setattr(close, 'run', run)
    return owner, record, original, gateway, control


def test_open_intake_closes_through_fresh_original_owner_plan(execution, tmp_path):
    owner, record, original, gateway, control = execution
    close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and record['human_tasks']['admission_close']['status'] == 'closed'
    assert record['human_tasks']['phase'] == 'selected'
    plans = [argv for argv in control['commands'] if argv[1] == 'plan']
    assert len(plans) == 1 and '-target=' + close.CONFIG in plans[0] and '-target=' + close.ROLLOUT in plans[0]
    assert '-replace=' + close.ROLLOUT in plans[0]
    evidence = Path(record['human_tasks']['admission_close']['directory'])
    backend = json.loads((evidence / 'backend.json').read_text())
    assert backend['key'] == 'dev/modules/webhook-ingress/terraform.tfstate'
    assert backend['bucket'] == 'adp-terraform-state-123456789012'
    inputs = json.loads((evidence / 'close.tfvars.json').read_text())
    assert inputs['agent_worker_admission_paused'] is False and inputs['task_api_worker_enabled'] is True
    assert inputs[close.READY] is False
    assert inputs['agent_image'] == WORKER
    assert inputs['environment'] == record['environment'] and inputs['aws_region'] == record['region']
    assert close.owned(control['current'], 'kubernetes_config_map', 'worker_gateway')['data']['ADP_TASK_API_HUMAN_ENABLED'] == 'true'


def test_targeted_close_reconciles_omitted_aggregate_output_before_claiming_closure(execution, tmp_path):
    owner, record, original, gateway, control = execution
    control['stale_output'] = True
    close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and control['output_applied']
    plans = [argv for argv in control['commands'] if argv[1] == 'plan']
    assert len(plans) == 2 and '-refresh-only' in plans[1]
    assert not any(arg.startswith(('-target=', '-replace=')) for arg in plans[1])
    assert record['human_tasks']['admission_close']['status'] == 'closed'
    assert record['human_tasks']['phase'] == 'selected'
    assert close.settings(control['current']) == dict(close.settings(original), **{close.READY: False})
    assert owner.overlay.call_args.args == (tmp_path, 'webhook-ingress', {close.READY: False})
    evidence = Path(record['human_tasks']['admission_close']['directory'])
    assert json.loads((evidence / 'runtime-after.json').read_text())['admission'] == [dict.fromkeys(close.FLAGS, 'false')]
    assert (evidence / 'close-output.tfplan').stat().st_mode & 0o777 == 0o600
    assert record['human_tasks']['admission_close']['output_reconciliation']['plan_sha256'] == close.digest(evidence / 'close-output.tfplan')


def test_output_refresh_refuses_unrelated_drift_after_successful_close(execution, tmp_path):
    owner, record, original, gateway, control = execution
    control['stale_output'] = True
    control['output_plan'] = output_plan(original)
    control['output_plan']['resource_drift'] = [{'address': 'aws_iam_role.retained', 'change': {'actions': ['update']}}]
    with pytest.raises(ValueError, match='cannot change or refresh resource drift'):
        close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and not control['output_applied']
    assert record['human_tasks']['admission_close']['status'] == 'failed'
    assert record['human_tasks']['phase'] == 'failed_admission_uncertain'
    owner.overlay.assert_not_called()


def test_output_refresh_rechecks_original_backend_before_its_apply(execution, tmp_path):
    owner, record, original, gateway, control = execution
    control['stale_output'] = True
    control['before_output_apply'] = lambda: control['current'].update(serial=100)
    with pytest.raises(ValueError, match='backend changed after admission-close output plan'):
        close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and not control['output_applied']
    assert record['human_tasks']['admission_close']['status'] == 'failed'
    owner.overlay.assert_not_called()


@pytest.mark.parametrize('failure', ['apply', 'stale_output', 'open_replica'])
def test_output_refresh_never_claims_closure_after_failure(execution, tmp_path, monkeypatch, failure):
    owner, record, original, gateway, control = execution
    control['stale_output'] = True
    original_run = close.run
    def run(argv, **kwargs):
        if argv[1] == 'apply' and Path(argv[-1]).name == 'close-output.tfplan':
            if failure == 'apply':
                raise ValueError('Output apply failed')
            if failure == 'stale_output':
                return ''
        return original_run(argv, **kwargs)
    monkeypatch.setattr(close, 'run', run)
    if failure == 'open_replica':
        original_runtime = close.runtime
        def runtime(*args):
            value = original_runtime(*args)
            if control['output_applied']:
                value['admission'].append(dict.fromkeys(close.FLAGS, 'true'))
            return value
        monkeypatch.setattr(close, 'runtime', runtime)
    expected = {'apply': 'Output apply failed', 'stale_output': 'does not confirm closed admission',
                'open_replica': 'did not close on every retained gateway replica'}
    with pytest.raises(ValueError, match=expected[failure]):
        close.close(owner, tmp_path, record, original, gateway)
    assert control['applied']
    assert record['human_tasks']['admission_close']['status'] == 'failed'
    assert record['human_tasks']['phase'] == 'failed_admission_uncertain'
    owner.overlay.assert_not_called()


@pytest.mark.parametrize('invalid', ['mutable', 'foreign', 'unbound', 'ambiguous'])
def test_close_does_not_replace_or_trust_an_unbound_worker_image(execution, tmp_path, invalid):
    owner, record, original, gateway, control = execution
    containers = control['runtime']['consumer']['spec']['jobTargetRef']['template']['spec']['containers']
    if invalid == 'mutable':
        containers[0]['image'] = WORKER.split('@')[0] + ':latest'
    elif invalid == 'foreign':
        containers[0]['image'] = WORKER.replace(record['account'], '999999999999')
    elif invalid == 'unbound':
        containers[0]['image'] = WORKER[:-1] + 'c'
    else:
        containers.append(copy.deepcopy(containers[0]))
    with pytest.raises(ValueError, match='worker image'):
        close.close(owner, tmp_path, record, original, gateway)
    assert not control['commands'] and not control['applied']


def test_close_overrides_stale_release_file_only_with_installed_bindings(execution, tmp_path):
    owner, record, original, gateway, control = execution
    (tmp_path / 'webhook-ingress.tfvars.json').write_text(json.dumps({
        'agent_image': 'foreign/release:latest', 'environment': 'unrelated', 'aws_region': 'us-west-2'}))
    (tmp_path / 'worker-installation-webhook-ingress.tfvars.json').write_text(json.dumps({
        'agent_image': 'new/release:latest', 'agent_worker_admission_paused': True}))
    close.close(owner, tmp_path, record, original, gateway)
    evidence = Path(record['human_tasks']['admission_close']['directory'])
    inputs = json.loads((evidence / 'close.tfvars.json').read_text())
    assert inputs['agent_image'] == WORKER and inputs['environment'] == record['environment']
    assert inputs['aws_region'] == record['region'] and inputs['agent_worker_admission_paused'] is False


def test_uncertain_admission_with_closed_config_still_rolls_every_replica(execution, tmp_path):
    owner, record, original, gateway, control = execution
    original, plan, data = fixture(False)
    control['current'].clear()
    control['current'].update(copy.deepcopy(original))
    control['plan'] = plan
    owner.kube.return_value['data'] = data
    record['human_tasks']['phase'] = 'failed_admission_uncertain'
    close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and record['human_tasks']['admission_close']['status'] == 'closed'


def test_changed_backend_after_plan_never_applies_or_replays(execution, tmp_path):
    owner, record, original, gateway, control = execution
    control['before_apply'] = lambda: control['current'].update(serial=100)
    with pytest.raises(ValueError, match='backend changed'):
        close.close(owner, tmp_path, record, original, gateway)
    assert not control['applied'] and not any(argv[1] == 'apply' for argv in control['commands'])
    assert record['human_tasks']['phase'] == 'failed_admission_uncertain'


def test_failed_plan_keeps_consumers_and_a_retry_makes_a_new_plan(execution, tmp_path):
    owner, record, original, gateway, control = execution
    control['plan']['resource_changes'][0]['change']['after']['data']['ADP_TASK_API_WORKER_ENABLED'] = 'false'
    with pytest.raises(ValueError):
        close.close(owner, tmp_path, record, original, gateway)
    first = record['human_tasks']['admission_close']['directory']
    assert not control['applied']
    control['plan'] = fixture()[1]
    close.close(owner, tmp_path, record, original, gateway)
    assert control['applied'] and record['human_tasks']['admission_close']['directory'] != first
    assert len([args for args in control['commands'] if args[1] == 'plan']) == 2


def test_other_admission_intent_is_never_overridden(execution, tmp_path):
    owner, record, original, gateway, control = execution
    original['outputs']['release_configuration']['value']['task_api_admission_enabled'] = True
    control['current'].update(copy.deepcopy(original))
    with pytest.raises(ValueError, match='Separately enabled'):
        close.close(owner, tmp_path, record, original, gateway)
    assert control['commands'] == [] and not control['applied']


def test_already_closed_preparation_retains_its_phase(execution, tmp_path):
    owner, record, original, gateway, control = execution
    original, _, data = fixture(False)
    control['current'].update(copy.deepcopy(original))
    owner.kube.return_value['data'] = data
    record['human_tasks']['phase'] = 'prepared'
    control['runtime']['admission'] = [{name: 'false' for name in close.FLAGS}]
    close.close(owner, tmp_path, record, original, gateway)
    assert record['human_tasks']['phase'] == 'prepared'
    assert record['human_tasks']['admission_close']['status'] == 'already_closed'
    assert control['commands'] == []


def test_fresh_uninstalled_runtime_needs_no_close_or_cloud_calls(tmp_path):
    owner = SimpleNamespace(identity=Mock(side_effect=AssertionError('no cloud reads')), save=Mock())
    record = {'fresh': True, 'human_tasks': {'selected': True, 'phase': 'selected'}}
    close.close(owner, tmp_path, record, {}, {})
    assert record['human_tasks']['admission_close']['status'] == 'not_installed'


def test_unconfigured_upgrade_needs_no_close_or_cloud_calls(tmp_path):
    owner = SimpleNamespace(identity=Mock(side_effect=AssertionError('no cloud reads')), save=Mock())
    record = {'fresh': False, 'human_tasks': {'selected': True, 'phase': 'selected'}}
    close.close(owner, tmp_path, record, {'resources': []}, {})
    assert record['human_tasks']['admission_close']['status'] == 'not_installed'


def test_live_open_config_with_closed_pods_is_not_a_closed_noop(execution, tmp_path):
    owner, record, original, gateway, control = execution
    original, _, _ = fixture(False)
    control['current'].update(copy.deepcopy(original))
    record['human_tasks']['phase'] = 'prepared'
    control['runtime']['admission'] = [{name: 'false' for name in close.FLAGS}]
    with pytest.raises(ValueError, match='no installer-owned admission receipt'):
        close.close(owner, tmp_path, record, original, gateway)
    assert not control['commands'] and not control['applied']


def test_private_evidence_does_not_overwrite_an_existing_file(tmp_path):
    path = tmp_path / 'proof.json'
    close.write(path, {'retained': True})
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        close.write(path, {'retained': False})
    assert json.loads(path.read_text()) == {'retained': True}


def test_provider_socket_directory_ignores_long_inherited_tmpdir(execution, tmp_path, monkeypatch):
    owner, record, original, gateway, control = execution
    monkeypatch.setenv('TMPDIR', str(tmp_path / ('deep' * 30)))
    original_run = close.run
    directories = []
    def check_run(argv, **kwargs):
        directories.append(kwargs['env']['TMPDIR'])
        return original_run(argv, **kwargs)
    monkeypatch.setattr(close, 'run', check_run)
    close.close(owner, tmp_path, record, original, gateway)
    assert directories and all(Path(path).parent == Path('/tmp') for path in directories)
    assert not os.path.exists(directories[0])
    evidence = Path(record['human_tasks']['admission_close']['directory'])
    assert (evidence / 'close.tfplan').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('foreign_owner', [False, True])
def test_runtime_checks_every_pod_belongs_to_the_retained_deployment(foreign_owner):
    account = '123456789012'
    image = f'{account}.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:' + SHA
    deployment = {'metadata': {'uid': 'deployment-uid', 'generation': 2},
                  'spec': {'replicas': 1, 'selector': {'matchLabels': {'app': 'bedrockgateway'}},
                           'template': {'metadata': {'annotations': {}},
                                        'spec': {'containers': [{'name': 'bedrockgateway', 'image': image}]}}},
                  'status': dict.fromkeys(('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'), 1)}
    deployment['status']['observedGeneration'] = 2
    pod = {'metadata': {'name': 'gateway-pod', 'ownerReferences': [
               {'controller': True, 'kind': 'ReplicaSet', 'name': 'gateway-rs', 'uid': 'rs-uid'}]},
           'status': {'containerStatuses': [{'name': 'bedrockgateway', 'ready': True, 'imageID': image}]}}
    replicaset = {'metadata': {'uid': 'rs-uid', 'ownerReferences': [
        {'controller': True, 'kind': 'Deployment', 'uid': 'other-deployment' if foreign_owner else 'deployment-uid'}]}}
    job = {'metadata': {'uid': 'worker-uid'}, 'spec': {'retained': True}}
    reads = {'deployment': deployment, 'pods': {'items': [pod]}, 'replicaset': replicaset}
    command = Mock(return_value=json.dumps(dict.fromkeys(close.FLAGS, 'false')))
    owner = SimpleNamespace(kube=lambda verb, kind, *args: reads[kind],
                            workers=SimpleNamespace(scaledjob=lambda: job, command=command))
    record = {'account': account, 'region': 'us-east-1', 'scaledjob_uid': 'worker-uid'}
    if foreign_owner:
        with pytest.raises(ValueError, match='not owned by the retained Deployment'):
            close.runtime(owner, record, close.FLAGS)
        command.assert_not_called()
    else:
        result = close.runtime(owner, record, close.FLAGS)
        assert result['admission'] == [dict.fromkeys(close.FLAGS, 'false')]


@pytest.mark.parametrize('outcome', ['removed', 'timeout', 'foreign'])
def test_terminating_admission_pods_must_finish_under_the_original_owner(monkeypatch, outcome):
    deployment = {'metadata': {'uid': 'deployment-uid'}, 'spec': {'selector': {'matchLabels': {'app': 'gateway'}}}}
    baseline = {'gateway_uid': 'deployment-uid', 'gateway_spec': deployment['spec']}
    pod = {'metadata': {'deletionTimestamp': '2026-01-01T00:00:00Z', 'ownerReferences': [
        {'controller': True, 'kind': 'ReplicaSet', 'name': 'gateway-old', 'uid': 'old-rs'}]}}
    replicaset = {'metadata': {'uid': 'old-rs', 'ownerReferences': [
        {'controller': True, 'kind': 'Deployment', 'uid': 'foreign' if outcome == 'foreign' else 'deployment-uid'}]}}
    events = []
    def kube(*args):
        events.append(args)
        assert args[0] == 'get'
        if args[1] == 'deployment':
            return deployment
        if args[1] == 'replicaset':
            return replicaset
        return {'items': [pod] if outcome != 'removed' or sum(event[1] == 'pods' for event in events) == 1 else []}
    clock = iter([0, 0, 301])
    monkeypatch.setattr(close.time, 'monotonic', lambda: next(clock))
    sleep = Mock()
    monkeypatch.setattr(close.time, 'sleep', sleep)
    owner = SimpleNamespace(kube=kube)
    if outcome == 'removed':
        close.wait_terminating(owner, baseline)
        sleep.assert_called_once_with(5)
    else:
        with pytest.raises(ValueError, match='did not terminate' if outcome == 'timeout' else 'not owned'):
            close.wait_terminating(owner, baseline)
    assert all(event[0] == 'get' for event in events)


def test_termination_failure_never_claims_admission_closed(execution, tmp_path, monkeypatch):
    owner, record, original, gateway, control = execution
    def pending(*args):
        raise ValueError('Old gateway admission replicas did not terminate')
    monkeypatch.setattr(close, 'wait_terminating', pending)
    with pytest.raises(ValueError, match='did not terminate'):
        close.close(owner, tmp_path, record, original, gateway)
    assert control['applied']
    assert record['human_tasks']['phase'] == 'failed_admission_uncertain'
    assert record['human_tasks']['admission_close']['status'] == 'failed'
