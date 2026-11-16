import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location('gitlab_flow_configuration', Path(__file__).resolve().parents[1] / 'configure.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)

ACCOUNT = '123456789012'
OLD = {'AGENT_AUTHORITY_ENABLED': 'true', 'ADP_WORK_CLAIMS_ENABLED': 'true',
       'ADP_PRODUCT_STORY_DISPATCH_ENABLED': 'true', 'EXISTING_SECRET': 'private-fixture',
       'BG_ORCH_DISPATCH_REPO': 'acme/repo'}


class Runtime(module.Configuration):
    def __init__(self, *, execute=False):
        super().__init__(SimpleNamespace(account=ACCOUNT, region='us-east-1', environment='test', repository='acme/repo',
                                        gateway_revision='a' * 40, worker_revision='b' * 40, gateway_run=12, worker_run=13,
                                        expected_tick_environment_sha256=module.digest(OLD), execute=execute, automation_registry=False))
        self.variables = dict(OLD)
        self.flag = 'false'
        self.writes = []
        self.complete_release = True
        self.principal = f'arn:aws:sts::{ACCOUNT}:assumed-role/adp-test-gitlab-flow-trusted-deployment/reviewed'

    def command(self, args, timeout=60):
        assert args[:2] == ['gh', 'api']
        gateway = '/runs/12' in args[2]
        if '/jobs?' in args[2]:
            return {'total_count': 1, 'jobs': [{'name': 'Build and Deploy Backend' if gateway else 'Roll out Agent Runtime Image',
                                               'conclusion': 'success' if self.complete_release else 'skipped'}]}
        return {'head_sha': ('a' if gateway else 'b') * 40, 'head_branch': 'main', 'event': 'push',
                'path': '.github/workflows/' + ('gateway-deploy.yml' if gateway else 'agent-worker-image.yml'),
                'status': 'completed', 'conclusion': 'success'}

    def aws(self, *args):
        if args[:2] == ('sts', 'get-caller-identity'):
            return {'Account': ACCOUNT, 'Arn': self.principal}
        if args[:2] == ('ecr', 'describe-images'):
            return {'imageDetails': [{'imageDigest': 'sha256:' + ('c' if args[3] == 'adp-gateway' else 'd') * 64}]}
        config = {'FunctionArn': self.function, 'State': 'Active', 'LastUpdateStatus': 'Successful',
                  'Environment': {'Variables': dict(self.variables)}, 'Role': 'unchanged-runtime-role', 'RevisionId': 'before'}
        if args[:2] == ('lambda', 'get-function'):
            return {'Configuration': config, 'Code': {'ResolvedImageUri': self.image('adp-gateway', self.args.gateway_revision)}}
        if args[:2] == ('lambda', 'get-function-configuration'):
            return config
        if args[:2] == ('lambda', 'update-function-configuration'):
            payload = json.loads(Path(args[3].removeprefix('file://')).read_text())
            assert set(payload) == {'FunctionName', 'RevisionId', 'Environment'}
            assert payload['FunctionName'] == self.function and payload['RevisionId'] == 'before'
            self.variables = payload['Environment']['Variables']
            self.writes.append('tick_environment')
            return {}
        if args[:2] == ('ssm', 'put-parameter'):
            assert args[3] == '/adp/test/gateway/gitlab-flow-enabled'
            self.flag = args[7]
            self.writes.append('flag')
            return {'Version': 2}
        if args[:2] == ('ssm', 'get-parameter'):
            if args[3].endswith('deployed-worker-image'):
                value = json.dumps({'revision': self.args.worker_revision, 'image': self.image('adp-agent-runtime', self.args.worker_revision)})
            elif args[3].endswith('model-root-bindings'):
                value = json.dumps([{'source': 'gitlab', 'product_id': 'product-a', 'adp_project_id': 'project-a'}])
            else:
                value = self.flag
            return {'Parameter': {'Type': 'String', 'Value': value, 'Version': 1}}
        raise AssertionError(args)


def test_preflight_is_read_only_and_does_not_disclose_environment():
    runtime = Runtime()
    result = runtime.run()
    assert not runtime.writes and result['executed'] is False
    assert 'private-fixture' not in json.dumps(result)
    assert result['changed_keys'] == ['ADP_GITLAB_FLOW_ENABLED', 'ADP_MODEL_ROOT_BINDINGS_PARAMETER', 'BG_ORCH_DISPATCH_REPO',
                                      'FEATURE_GITLAB_ENABLED']


def test_execution_changes_only_reviewed_configuration_and_preserves_authority():
    runtime = Runtime(execute=True)
    result = runtime.run()
    assert result['executed'] and result['tick_configuration_verified']
    assert runtime.writes == ['tick_environment', 'flag']
    assert runtime.variables['EXISTING_SECRET'] == OLD['EXISTING_SECRET']
    assert runtime.variables['AGENT_AUTHORITY_ENABLED'] == 'true'
    assert runtime.variables['FEATURE_GITLAB_ENABLED'] == 'true'
    assert runtime.variables['ADP_MODEL_ROOT_BINDINGS_PARAMETER'] == '/adp/test/gateway/model-root-bindings'
    assert 'private-fixture' not in json.dumps(result)


@pytest.mark.parametrize('failure', ['stale_environment', 'wrong_principal', 'build_only', 'product_disabled'])
def test_failed_preflight_cannot_write(failure):
    runtime = Runtime(execute=True)
    if failure == 'stale_environment':
        runtime.variables['OTHER_CHANGE'] = 'new'
    elif failure == 'wrong_principal':
        runtime.principal = f'arn:aws:sts::{ACCOUNT}:assumed-role/devbox/session'
    elif failure == 'build_only':
        runtime.complete_release = False
    else:
        runtime.variables['ADP_PRODUCT_STORY_DISPATCH_ENABLED'] = 'false'
        runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    with pytest.raises(ValueError):
        runtime.run()
    assert not runtime.writes


def test_reconciled_retry_does_not_repeat_verified_writes():
    runtime = Runtime(execute=True)
    runtime.variables = module.desired_environment(OLD, 'test')
    runtime.flag = 'true'
    runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    assert runtime.run()['executed']
    assert not runtime.writes


def test_enabled_flow_repairs_missing_product_home_flag_without_releasing_again():
    runtime = Runtime(execute=True)
    runtime.variables = module.desired_environment(OLD, 'test')
    del runtime.variables['FEATURE_GITLAB_ENABLED']
    runtime.flag = 'true'
    runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    result = runtime.run()
    assert result['changed_keys'] == ['FEATURE_GITLAB_ENABLED']
    assert runtime.variables['FEATURE_GITLAB_ENABLED'] == 'true'
    assert runtime.writes == ['tick_environment']
    assert result['next_gate'] == 'matching readiness, then native flow execution'


def registry_runtime():
    runtime = Runtime(execute=True)
    runtime.args.automation_registry = True
    runtime.flag = 'true'
    runtime.variables.update(ADP_GITLAB_FLOW_ENABLED='true', FEATURE_GITLAB_ENABLED='true')
    runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    return runtime


def test_registry_configuration_only_adds_table_and_is_idempotent():
    runtime = registry_runtime()
    before = dict(runtime.variables)
    result = runtime.run()
    assert result['changed_keys'] == ['ADP_GITLAB_AUTOMATION_TABLE']
    assert runtime.variables == {**before, 'ADP_GITLAB_AUTOMATION_TABLE': 'adp-test-gitlab-automation'}
    assert runtime.writes == ['tick_environment']
    runtime.writes.clear()
    runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    assert runtime.run()['changed_keys'] == []
    assert runtime.writes == []


@pytest.mark.parametrize('key', ['ADP_GITLAB_FLOW_ENABLED', 'FEATURE_GITLAB_ENABLED'])
def test_registry_configuration_cannot_enable_flow_flags(key):
    runtime = registry_runtime()
    runtime.variables[key] = 'false'
    runtime.args.expected_tick_environment_sha256 = module.digest(runtime.variables)
    with pytest.raises(ValueError, match='must already be enabled'):
        runtime.run()
    assert not runtime.writes


def test_registry_configuration_requires_existing_rollout_choice():
    runtime = registry_runtime()
    runtime.flag = 'false'
    with pytest.raises(ValueError, match='parameter must already be enabled'):
        runtime.run()
    assert not runtime.writes


def test_registry_configuration_retains_release_gate():
    runtime = registry_runtime()
    runtime.complete_release = False
    with pytest.raises(ValueError, match='deployment job'):
        runtime.run()
    assert not runtime.writes
