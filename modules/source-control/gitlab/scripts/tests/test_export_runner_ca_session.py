"""Managed CA export ownership, ambiguous-write/session and cleanup regressions."""
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
from types import SimpleNamespace

import pytest

from test_export_runner_ca import certificates, OPERATION

spec = importlib.util.spec_from_file_location('managed_ca', Path(__file__).parents[1] / 'export-runner-ca-session.py')
managed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(managed)
ACCOUNT = '123456789012'
REGION = 'us-east-1'
OPERATOR = f'arn:aws:iam::{ACCOUNT}:role/example-operator'
ROLE = f'arn:aws:iam::{ACCOUNT}:role/adp-dev-gitlab-runner-ca-exporter'
ALB = f'arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/example/0123456789abcdef'
LISTENER = ALB.replace('loadbalancer', 'listener') + '/0123456789abcdef'
CERT = f'arn:aws:acm:{REGION}:{ACCOUNT}:certificate/00000000-0000-4000-8000-000000000001'
SECRET = f'arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:adp/dev/gitlab/ca-chain-a1b2c3'
INSTANCE = 'i-00000000000000001'
VPC = 'vpc-00000000000000001'
SUBNET = 'subnet-00000000000000001'
DNS = 'internal-example-123.us-east-1.elb.amazonaws.com'
OPERATOR_ID = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/example-operator/current',
               'UserId': 'AROAEXAMPLEOPERATOR:current'}
EXPORTER_ID = {'Account': ACCOUNT, 'Arn': f'arn:aws:sts::{ACCOUNT}:assumed-role/adp-dev-gitlab-runner-ca-exporter/current',
               'UserId': 'AROAEXAMPLEEXPORTER:current'}
SESSION_ID = 'example-operator-0123456789abcdef'
TOKEN = 'private-session-token-never-argv-or-receipt'


def state():
    return {'lineage': '11111111-2222-4333-8444-555555555555', 'serial': 1, 'resources': [], 'outputs': {}}


def add_resource(state, kind, name, attrs, index=None):
    state['resources'].append({'mode': 'managed', 'type': kind, 'name': name,
                               'instances': [{'index_key': index, 'attributes': attrs}]})


def set_output(state, name, value):
    state['outputs'][name] = {'value': value}


class SessionProvider:
    def __init__(self):
        self.records, self.starts, self.terminates = [], [], []
        self.failure, self.termination_failure = None, None

    def describe_instance_information(self, **kwargs):
        assert kwargs == {'Filters': [{'Key': 'InstanceIds', 'Values': [INSTANCE]}]}
        return {'InstanceInformationList': [{'InstanceId': INSTANCE, 'PingStatus': 'Online', 'AgentVersion': '3.3.4793.0'}]}

    def describe_sessions(self, **kwargs):
        assert kwargs['Filters'] == [{'key': 'Target', 'value': INSTANCE}]
        if self.failure == 'listing_unavailable':
            raise RuntimeError(TOKEN)
        values = [item for item in self.records if (item['Status'] == 'Connected') == (kwargs['State'] == 'Active')]
        return {'Sessions': copy.deepcopy(values)}

    def start_session(self, **kwargs):
        self.starts.append(kwargs)
        if self.failure == 'not_created':
            raise TimeoutError(TOKEN)
        record = {'SessionId': SESSION_ID, 'Owner': OPERATOR_ID['Arn'], 'Reason': kwargs['Reason'],
                  'Target': INSTANCE, 'DocumentName': managed.DOCUMENT,
                  'StartDate': datetime.now(timezone.utc), 'Status': 'Connected'}
        if self.failure == 'other_owner':
            record['Owner'] = 'other-operator'
        self.records.append(record)
        if self.failure == 'multiple':
            self.records.append({**record, 'SessionId': SESSION_ID + '-second'})
        if self.failure == 'lost_response':
            raise TimeoutError(TOKEN)
        response = {'SessionId': SESSION_ID, 'TokenValue': TOKEN,
                    'StreamUrl': f'wss://ssmmessages.{REGION}.amazonaws.com/v1/data-channel/{SESSION_ID}?role=publish_subscribe'}
        if self.failure == 'missing_id':
            response.pop('SessionId')
        if self.failure == 'bad_endpoint':
            response['StreamUrl'] = 'wss://untrusted.example.test/' + SESSION_ID
        return response

    def terminate_session(self, **kwargs):
        self.terminates.append(kwargs)
        assert kwargs == {'SessionId': SESSION_ID}
        for item in self.records:
            if item['SessionId'] == SESSION_ID:
                item['Status'] = 'Terminating' if self.termination_failure == 'still_terminating' else 'Terminated'
        if self.termination_failure == 'lost_response':
            raise TimeoutError(TOKEN)
        return {'SessionId': SESSION_ID}


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    leaf, root = certificates()
    root_file = tmp_path / 'root.pem'
    root_file.write_text(root)
    plugin = tmp_path / 'session-manager-plugin'
    plugin.write_bytes(b'fake test plugin')
    config = {'operation_id': OPERATION, 'account_id': ACCOUNT, 'region': REGION, 'environment': 'dev',
              'aws_profile': 'example', 'operator_role_arn': OPERATOR, 'state_bucket': f'adp-terraform-state-{ACCOUNT}',
              'state_keys': {name: f'dev/modules/example-{name}/terraform.tfstate' for name in ('gitlab', 'tls', 'exporter')},
              'approved_root_file': str(root_file), 'approved_root_sha256': hashlib.sha256(root.encode()).hexdigest(),
              'plugin_file': str(plugin)}
    states = {name: state() for name in ('gitlab', 'tls', 'exporter')}
    role = {'arn': ROLE, 'name': ROLE.rsplit('/', 1)[-1], 'unique_id': 'AROAEXAMPLEEXPORTER',
            'assume_role_policy': json.dumps({'Statement': [{'Principal': {'AWS': OPERATOR}}]})}
    grant = {'role': role['name'], 'name': role['name'], 'policy': json.dumps({'Statement': []})}
    add_resource(states['gitlab'], 'aws_instance', 'gitlab', {'id': INSTANCE, 'subnet_id': SUBNET})
    add_resource(states['gitlab'], 'aws_lb', 'gitlab', {'arn': ALB, 'dns_name': DNS, 'internal': True,
                 'load_balancer_type': 'application', 'vpc_id': VPC, 'security_groups': ['sg-00000000000000001']})
    add_resource(states['gitlab'], 'aws_lb_listener', 'https', {'arn': LISTENER, 'load_balancer_arn': ALB,
                 'port': 443, 'protocol': 'HTTPS', 'certificate_arn': CERT}, 0)
    add_resource(states['gitlab'], 'aws_iam_role_policy', 'runner_ca_exporter', grant, 0)
    add_resource(states['gitlab'], 'aws_secretsmanager_secret', 'runner_ca', {'name': 'adp/dev/gitlab/ca-chain', 'arn': SECRET})
    add_resource(states['gitlab'], 'aws_secretsmanager_secret_policy', 'runner_ca', {'secret_arn': SECRET, 'policy': grant['policy']})
    add_resource(states['tls'], 'aws_acm_certificate', 'endpoint', {'arn': CERT})
    add_resource(states['tls'], 'tls_self_signed_cert', 'ca', {'cert_pem': root})
    add_resource(states['tls'], 'tls_private_key', 'ca', {'private_key_pem': 'private-key-must-never-be-written'})
    add_resource(states['exporter'], 'aws_iam_role', 'runner_ca_exporter', role)
    for name, value in {'alb_arn': ALB, 'instance_id': INSTANCE, 'gitlab_runner_url': 'https://gitlab.example.test/gitlab',
                        'gitlab_runner_ca_secret_arn': SECRET}.items():
        set_output(states['gitlab'], name, value)
    for name, value in {'gitlab_domain': 'gitlab.example.test', 'certificate_arn': CERT,
                        'root_certificate_pem': root, 'root_certificate_sha256': config['approved_root_sha256']}.items():
        set_output(states['tls'], name, value)
    ssm = SessionProvider()
    calls, launched, stopped = [], [], []
    live_role = {'Arn': ROLE, 'RoleId': role['unique_id'], 'AssumeRolePolicyDocument': json.loads(role['assume_role_policy'])}
    def get_role(**kwargs):
        return {'Role': {'Arn': OPERATOR, 'RoleId': 'AROAEXAMPLEOPERATOR'}
                if kwargs['RoleName'] == 'example-operator' else live_role}
    def get_object(**kwargs):
        assert kwargs['ExpectedBucketOwner'] == ACCOUNT and kwargs['Bucket'] == config['state_bucket']
        name = next(name for name, key in config['state_keys'].items() if key == kwargs['Key'])
        return {'Body': io.BytesIO(json.dumps(states[name]).encode()), 'ServerSideEncryption': 'AES256',
                'VersionId': 'original-version', 'ResponseMetadata': {'RequestId': 'example-request'}}
    services = {
        's3': SimpleNamespace(get_object=get_object),
        'sts': SimpleNamespace(get_caller_identity=lambda: OPERATOR_ID,
             assume_role=lambda **kwargs: {'Credentials': {'AccessKeyId': 'local-access-key',
                                                           'SecretAccessKey': 'local-secret-key', 'SessionToken': 'local-aws-token'}}),
        'iam': SimpleNamespace(get_role=get_role,
             list_role_policies=lambda **kwargs: {'PolicyNames': [grant['name']]},
             list_attached_role_policies=lambda **kwargs: {'AttachedPolicies': []},
             get_role_policy=lambda **kwargs: {'PolicyDocument': json.loads(grant['policy'])}),
        'ec2': SimpleNamespace(describe_instances=lambda **kwargs: {'Reservations': [{'Instances': [{
             'InstanceId': INSTANCE, 'SubnetId': SUBNET, 'VpcId': VPC, 'State': {'Name': 'running'}}]}]}),
        'ssm': ssm,
        'elbv2': SimpleNamespace(describe_load_balancers=lambda **kwargs: {'LoadBalancers': [{
             'LoadBalancerArn': ALB, 'DNSName': DNS, 'VpcId': VPC, 'Scheme': 'internal', 'Type': 'application',
             'State': {'Code': 'active'}, 'SecurityGroups': ['sg-00000000000000001']}]},
             describe_listeners=lambda **kwargs: {'Listeners': [{'ListenerArn': LISTENER, 'LoadBalancerArn': ALB,
             'Port': 443, 'Protocol': 'HTTPS', 'Certificates': [{'CertificateArn': CERT}]}]}),
        'secretsmanager': SimpleNamespace(describe_secret=lambda **kwargs: {'ARN': SECRET, 'Name': 'adp/dev/gitlab/ca-chain'},
             get_resource_policy=lambda **kwargs: {'ResourcePolicy': grant['policy']}),
        'acm': SimpleNamespace(get_certificate=lambda **kwargs: {'Certificate': leaf, 'CertificateChain': root})}
    def client(name, **kwargs):
        calls.append((name, kwargs))
        return services[name]
    sdk = SimpleNamespace(client=client)
    plugin_proof = {'version': managed.PLUGIN_VERSION, 'sha256': '0' * 64, 'response_interface': managed.RESPONSE_ENV}
    monkeypatch.setattr(managed, 'plugin_binding', lambda path: copy.deepcopy(plugin_proof))
    plan = managed.prepare(config, sdk)
    plan['execution_path'] = str(tmp_path / 'execution.json')
    real_popen = subprocess.Popen
    def popen(args, **kwargs):
        if args[0] != config['plugin_file']:
            return real_popen(args, **kwargs)
        launched.append((args, kwargs))
        return SimpleNamespace(pid=123456, poll=lambda: None)
    monkeypatch.setattr(managed.subprocess, 'Popen', popen)
    monkeypatch.setattr(managed, 'process_identity', lambda pid: {'pid': pid, 'start_ticks': '100', 'process_group': pid})
    monkeypatch.setattr(managed, 'wait_forward', lambda process, port: None)
    monkeypatch.setattr(managed, 'owned_listener_inodes', lambda pid, port: ['12345'])
    monkeypatch.setattr(managed, 'listening_inodes', lambda port: {})
    monkeypatch.setattr(managed, 'stop_plugin', lambda process: stopped.append(process))
    monkeypatch.setattr(managed.time, 'sleep', lambda _: None)
    export_calls, local_creds = [], []
    def export(*args, **kwargs):
        export_calls.append((args, kwargs))
        return {'status': 'exported', 'version_id': OPERATION}
    monkeypatch.setattr(managed.exporter, 'export_ca', export)
    def session_factory(**kwargs):
        local_creds.append(kwargs)
        return SimpleNamespace(client=lambda name, **unused: SimpleNamespace(get_caller_identity=lambda: EXPORTER_ID))
    return SimpleNamespace(**locals())


def test_prepare_is_read_only_and_contains_only_public_bindings(scenario):
    data = json.dumps(scenario.plan)
    assert 'private-key-must-never-be-written' not in data and 'BEGIN CERTIFICATE' not in data
    assert not scenario.ssm.starts and not scenario.export_calls
    assert scenario.plan['request']['Parameters']['host'] == [DNS]
    assert scenario.plan['request']['Parameters']['portNumber'] == ['443']


def test_managed_success_uses_env_token_local_credentials_and_exact_cleanup(scenario, monkeypatch):
    for name in ('HTTPS_PROXY', 'AWS_SSM_PLUGIN_ADDITIONAL_STREAM_HOSTS', 'AWS_ACCESS_KEY_ID'):
        monkeypatch.setenv(name, 'must-not-enter-plugin')
    receipt = managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    assert receipt['status'] == 'complete' and receipt['ca_export_verified'] and receipt['session_cleanup_verified']
    assert scenario.ssm.terminates == [{'SessionId': SESSION_ID}]
    assert len(scenario.ssm.starts) == len(scenario.launched) == 1
    args, kwargs = scenario.launched[0]
    assert args[1] == managed.RESPONSE_ENV and TOKEN not in json.dumps(args)
    assert json.loads(kwargs['env'][managed.RESPONSE_ENV])['TokenValue'] == TOKEN
    assert all(name not in kwargs['env'] for name in ('HTTPS_PROXY', 'AWS_SSM_PLUGIN_ADDITIONAL_STREAM_HOSTS', 'AWS_ACCESS_KEY_ID'))
    assert kwargs['stdout'] == kwargs['stderr'] == subprocess.DEVNULL
    assert scenario.local_creds[0]['aws_secret_access_key'] == 'local-secret-key'
    exported_args, exported_kwargs = scenario.export_calls[0]
    assert exported_args[4] == 'https://gitlab.example.test/gitlab'
    assert exported_args[5] == scenario.config['approved_root_file']
    assert exported_kwargs == {'ssm_local_port': scenario.plan['local_port'], 'client_request_token': OPERATION}
    for name, config in scenario.calls:
        if name == 'ssm' and config:
            assert config['config'].retries == {'total_max_attempts': 1}
    stored = Path(scenario.plan['execution_path']).read_text()
    assert all(secret not in stored for secret in (TOKEN, 'local-secret-key', 'local-access-key', 'local-aws-token'))


@pytest.mark.parametrize('failure', ['lost_response', 'missing_id', 'bad_endpoint'])
def test_bad_or_lost_start_response_is_reconciled_and_never_retried(scenario, failure):
    scenario.ssm.failure = failure
    with pytest.raises(managed.SessionError):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    receipt = json.loads(Path(scenario.plan['execution_path']).read_text())
    assert receipt['session_cleanup_verified'] and not receipt['ca_export_verified']
    assert len(scenario.ssm.starts) == 1 and scenario.ssm.terminates == [{'SessionId': SESSION_ID}]
    assert not scenario.export_calls and not scenario.launched


@pytest.mark.parametrize('failure', ['not_created', 'multiple', 'other_owner'])
def test_ambiguous_ownership_never_guesses_absence_or_terminates_unproven_sessions(scenario, failure):
    scenario.ssm.failure = failure
    with pytest.raises(managed.SessionError):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    receipt = json.loads(Path(scenario.plan['execution_path']).read_text())
    assert not receipt['session_cleanup_verified'] and not receipt['ca_export_verified']
    assert len(scenario.ssm.starts) == 1 and not scenario.ssm.terminates


@pytest.mark.parametrize('stage', ['listener', 'export', 'signal'])
def test_host_export_or_signal_failure_always_cleans_exact_session(scenario, monkeypatch, stage):
    def failure(*args, **kwargs):
        if stage == 'signal':
            signal.raise_signal(signal.SIGTERM)
        raise managed.SessionError('synthetic_failure')
    monkeypatch.setattr(managed, 'wait_forward', failure) if stage != 'export' else monkeypatch.setattr(managed.exporter, 'export_ca', failure)
    old = signal.getsignal(signal.SIGTERM)
    with pytest.raises(managed.SessionError):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    assert signal.getsignal(signal.SIGTERM) == old
    receipt = json.loads(Path(scenario.plan['execution_path']).read_text())
    assert receipt['session_cleanup_verified'] and receipt['status'] == 'failed'
    assert scenario.stopped and len(scenario.ssm.terminates) == 1


def test_lost_termination_response_still_requires_real_terminal_history(scenario):
    scenario.ssm.termination_failure = 'lost_response'
    receipt = managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    assert receipt['session_cleanup_verified'] and receipt['termination_response_matched'] is False


def test_active_absence_without_terminal_history_is_not_cleanup_proof(scenario):
    scenario.ssm.termination_failure = 'still_terminating'
    with pytest.raises(managed.SessionError, match='termination_not_verified'):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    receipt = json.loads(Path(scenario.plan['execution_path']).read_text())
    assert receipt['ca_export_verified'] and not receipt['session_cleanup_verified']


def test_claimed_operation_cannot_start_again(scenario):
    managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    with pytest.raises(FileExistsError):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    assert len(scenario.ssm.starts) == 1


@pytest.mark.parametrize('mutation', ['source', 'state', 'request', 'root', 'plugin', 'ca_version'])
def test_pre_execution_binding_drift_refuses_before_session(scenario, mutation):
    if mutation == 'source':
        scenario.plan['source_sha256'][managed.SOURCES[0]] = '0' * 64
    elif mutation == 'state':
        scenario.states['gitlab']['serial'] += 1
    elif mutation == 'request':
        scenario.plan['request']['Parameters']['host'] = ['other.example.test']
    elif mutation == 'root':
        scenario.root_file.write_text('changed')
    elif mutation == 'plugin':
        scenario.plugin_proof['sha256'] = '1' * 64
    else:
        scenario.services['secretsmanager'].describe_secret = lambda **kwargs: {
            'ARN': SECRET, 'Name': 'adp/dev/gitlab/ca-chain', 'VersionIdsToStages': {'other': ['AWSCURRENT']}}
    with pytest.raises(managed.SessionError):
        managed.execute(scenario.plan, scenario.sdk, session_factory=scenario.session_factory)
    assert not scenario.ssm.starts


@pytest.mark.parametrize('replacement', ['222222222222', 'us-west-2'])
def test_original_secret_arn_cannot_diverge_from_local_write_account(scenario, replacement):
    secret = SECRET.replace(ACCOUNT if replacement.isdigit() else REGION, replacement)
    for item in scenario.states['gitlab']['resources']:
        attrs = item['instances'][0]['attributes']
        if item['type'] == 'aws_secretsmanager_secret':
            attrs['arn'] = secret
        if item['type'] == 'aws_secretsmanager_secret_policy':
            attrs['secret_arn'] = secret
    set_output(scenario.states['gitlab'], 'gitlab_runner_ca_secret_arn', secret)
    with pytest.raises(managed.SessionError, match='export_scope'):
        managed.original_bindings(scenario.config, scenario.states)


def test_complete_pagination_and_repeated_token_are_distinct():
    calls = []
    def describe(**kwargs):
        calls.append(kwargs)
        return {'Sessions': [{'SessionId': 'second'}]} if kwargs.get('NextToken') else {
            'Sessions': [{'SessionId': 'first'}], 'NextToken': 'next'}
    result = managed.sessions(SimpleNamespace(describe_sessions=describe), 'Active', INSTANCE)
    assert [item['SessionId'] for item in result] == ['first', 'second'] and len(calls) == 2
    with pytest.raises(managed.SessionError, match='incomplete'):
        managed.sessions(SimpleNamespace(describe_sessions=lambda **kwargs: {'Sessions': [], 'NextToken': 'same'}), 'Active', INSTANCE)


def test_listener_proof_accepts_only_this_process_ipv4_loopback_socket():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        assert managed.listener_snapshot(os.getpid(), listener.getsockname()[1])
    with socket.socket() as listener:
        listener.bind(('0.0.0.0', 0))
        listener.listen()
        with pytest.raises(managed.SessionError, match='owned_loopback'):
            managed.listener_snapshot(os.getpid(), listener.getsockname()[1])


@pytest.mark.parametrize('failure', [None, 'process_remains', 'port_remains', 'reused_pid'])
def test_recovery_kill_requires_original_process_and_port_closure(monkeypatch, failure):
    original = {'pid': 123456, 'start_ticks': '10', 'process_group': 123456}
    receipt = {'plugin_process': original, 'plugin_listener_inodes': ['100'], 'local_port': 43210}
    killed, present = [], [True]
    def identity(pid):
        if not present[0]:
            raise FileNotFoundError()
        return {**original, 'start_ticks': 'reused'} if failure == 'reused_pid' else original
    def kill(pid, sig):
        killed.append((pid, sig))
        if sig == signal.SIGKILL and failure != 'process_remains':
            present[0] = False
    monkeypatch.setattr(managed, 'process_identity', identity)
    monkeypatch.setattr(managed.os, 'killpg', kill)
    monkeypatch.setattr(managed.time, 'sleep', lambda _: None)
    monkeypatch.setattr(managed, 'listening_inodes', lambda port: {'100': ('tcp', '0100007F')} if failure == 'port_remains' else {})
    if failure in ('process_remains', 'port_remains'):
        with pytest.raises(managed.SessionError, match='shutdown_not_verified'):
            managed.stop_recorded_plugin(receipt)
        assert not receipt.get('plugin_cleanup_verified')
    else:
        managed.stop_recorded_plugin(receipt)
        assert receipt['plugin_cleanup_verified']
    assert killed == ([] if failure == 'reused_pid' else [(123456, signal.SIGTERM), (123456, signal.SIGKILL)])


@pytest.mark.parametrize('logging_config', [None, '<seelog minlevel="off"/>', '<seelog minlevel="info"/>',
                                           '<seelog minlevel="off"><exceptions><exception minlevel="debug"/></exceptions></seelog>'])
def test_plugin_requires_pinned_binary_environment_interface_and_no_logging(tmp_path, monkeypatch, logging_config):
    binary = b'verified-vendor-fixture AWS_SSM_START_SESSION_RESPONSE'
    plugin = tmp_path / 'plugin'
    plugin.write_bytes(binary)
    config = tmp_path / 'seelog.xml'
    if logging_config is not None:
        config.write_text(logging_config)
    monkeypatch.setattr(managed, 'PLUGIN_LOG_CONFIG', config)
    monkeypatch.setattr(managed, 'PLUGIN_SHA256', managed.sha(binary))
    monkeypatch.setattr(managed.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=(managed.PLUGIN_VERSION + '\n').encode()))
    if logging_config is None or logging_config == '<seelog minlevel="off"/>':
        proof = managed.plugin_binding(plugin)
        assert proof['response_in_argv'] is False
        plugin.write_bytes(binary + b'tampered')
        with pytest.raises(managed.SessionError, match='unverified'):
            managed.plugin_binding(plugin)
    else:
        with pytest.raises(managed.SessionError, match='logging_must_be_off'):
            managed.plugin_binding(plugin)
