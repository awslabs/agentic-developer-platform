"""Run the real stage with offline cloud/build boundaries; stop at foundation init."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]
MODULE = ROOT / 'modules/user-services/dev-box'
ACCOUNT = '111122223333'
PREFIX = '/adp/dev/dev-box/'
AMI = 'ami-0123456789abcdef0'
SOURCE = 'a' * 40

SHIM = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
state_path = Path(os.environ['FIXTURE_STATE'])
state = json.loads(state_path.read_text())
with open(os.environ['FIXTURE_LOG'], 'a') as stream:
    stream.write(json.dumps([name, *args]) + '\n')
def flag(key): return args[args.index(key) + 1]
prefix = '/adp/dev/dev-box/'
if name == 'git': print('a' * 40)
elif name == 'kubectl': print('arn:aws:iam::111122223333:role/gateway')
elif name == 'terraform':
    if '/infra/platform' not in args[0]: sys.exit(73)
    if 'apply' in args:
        state.update({prefix+'kms-key-arn': 'arn:aws:kms:us-east-1:111122223333:key/'+'a'*36,
                      prefix+'ssm-endpoint-security-group-id': 'sg-0123456789abcdef0'})
elif args[:2] == ['sts', 'get-caller-identity']: print('111122223333')
elif args[:2] == ['ssm', 'get-parameter']:
    value = state.get(flag('--name'))
    if value is None: sys.exit(255)
    print(value)
elif args[0] == 'dynamodb': print('[]' if '--output' in args and flag('--output') == 'json' else 'None')
elif args[0] == 'ec2': print('[]')
elif args[0] == 'eks': print('https://oidc.eks.us-east-1.amazonaws.com/id/ABC')
elif args[0] == 'rds': print('db-ABC')
elif args[:2] == ['s3', 'cp'] and args[-1].endswith('crew-profile.json'):
    Path(args[-1]).write_text(json.dumps({'revision': 'bundle-r1', 'bundle_sha256': 'b'*64, 'source_revision':'a'*40}))
elif args[0] not in ('s3', 's3api'): sys.exit('unexpected cloud operation: '+str(args))
state_path.write_text(json.dumps(state))
'''

PIPELINE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FIXTURE_LOG'], 'a') as stream:
    stream.write(json.dumps(['crew-release', *args]) + '\n')
if os.environ.get('PIPELINE_FAIL'): sys.exit(29)
assert '--apply' not in args
assert '--account-id' in args and args[args.index('--account-id')+1] == '111122223333'
if '--pin' in args:
    path=Path(os.environ['FIXTURE_STATE']); state=json.loads(path.read_text())
    state.update({'/adp/dev/dev-box/'+key: value for key, value in {
        'image-id':'ami-0123456789abcdef0', 'image-revision':'base-crew-r1',
        'image-source-revision':'a'*40, 'profile-revision':'r1'}.items()})
    path.write_text(json.dumps(state))
'''


@pytest.fixture
def stage(tmp_path):
    scripts = tmp_path / 'modules/user-services/dev-box/scripts'
    scripts.mkdir(parents=True)
    shutil.copy(MODULE / 'scripts/deploy-dev-box.sh', scripts)
    # The stage invokes bash: execute the Python fake at the same script boundary.
    pipeline = scripts / 'pipeline.py'
    pipeline.write_text(PIPELINE)
    (scripts / 'release-crew-image.sh').write_text('exec python3 "$(dirname "$0")/pipeline.py" "$@"\n')
    (scripts / 'build-dev-box-image.sh').write_text('echo \'["base-build"]\' >> "$FIXTURE_LOG"\n')
    platform = tmp_path / 'platform/scripts'
    platform.mkdir(parents=True)
    (platform / 'prepare-backends.py').write_text('pass\n')
    config = tmp_path / 'environments/dev/modules'
    config.mkdir(parents=True)
    foundation = config / 'dev-box.tfvars'
    foundation.write_text('account_id = "111122223333"\nregion = "us-east-1"\n'
                          'deployment_id = "customer-box"\npolicy_org_id = "customer"\n'
                          'crew_model_id = "approved-model"\nvpc_id = "vpc-0123456789abcdef0"\n')
    (config / 'dev-box-platform.tfvars').write_text('')
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    for command in ('aws', 'terraform', 'kubectl', 'git'):
        (binaries / command).write_text(SHIM)
        (binaries / command).chmod(0o755)
    state, log = tmp_path / 'state.json', tmp_path / 'calls.jsonl'
    state.write_text('{}')
    env = dict(os.environ, PATH=f'{binaries}:{os.environ["PATH"]}', FIXTURE_STATE=str(state), FIXTURE_LOG=str(log))

    class Stage:
        def run(self, *args):
            return subprocess.run(['bash', str(scripts / 'deploy-dev-box.sh'), '--env', 'dev', '--region', 'us-east-1', *args],
                                  env=env, capture_output=True, text=True)

        def published(self, profile='r1'):
            state.write_text(json.dumps({PREFIX+key: value for key, value in {
                'image-id': AMI, 'image-revision': 'base-crew-'+profile if profile else 'base-r1',
                'image-source-revision': SOURCE, 'profile-revision': profile}.items()}))

        @property
        def calls(self):
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    result = Stage()
    result.env, result.foundation, result.state = env, foundation, state
    return result


@pytest.mark.parametrize('existing', [False, True])
def test_new_and_base_only_install_build_crew_before_foundation(stage, existing):
    if existing:
        stage.published(profile='')
    result = stage.run()
    assert result.returncode == 73, result.stderr + result.stdout
    calls = stage.calls
    pipeline, = [call for call in calls if call[0] == 'crew-release']
    assert '--pin' in pipeline and '--apply' not in pipeline and '--skip-image' not in pipeline
    assert pipeline[pipeline.index('--crew-model-id')+1] == 'approved-model'
    assert calls.index(pipeline) > next(i for i, call in enumerate(calls) if call[0] == 'terraform' and 'apply' in call)
    assert calls[-1][0] == 'terraform' and '/infra' in calls[-1][1]
    assert not any(call[0] == 'base-build' for call in calls)


@pytest.mark.parametrize('args', [(), ('--skip-image',)])
def test_existing_crew_image_is_read_back_without_build_or_pin(stage, args):
    stage.published()
    result = stage.run(*args)
    assert result.returncode == 73, result.stderr + result.stdout
    pipeline, = [call for call in stage.calls if call[0] == 'crew-release']
    assert '--pin' not in pipeline and '--skip-image' in pipeline
    assert pipeline[pipeline.index('--profile-revision')+1] == 'r1'


def test_explicit_rebuild_and_cli_model_use_pipeline(stage):
    stage.published()
    result = stage.run('--build-image', '--crew-model-id', 'new-model')
    assert result.returncode == 73, result.stderr + result.stdout
    pipeline, = [call for call in stage.calls if call[0] == 'crew-release']
    assert '--pin' in pipeline and pipeline[pipeline.index('--crew-model-id')+1] == 'new-model'


def test_build_failure_prevents_foundation(stage):
    stage.env['PIPELINE_FAIL'] = 'true'
    result = stage.run()
    assert result.returncode == 1 and 'Crew image release failed' in result.stderr
    assert not any(call[0] == 'terraform' and '/infra/platform' not in call[1] for call in stage.calls)


def test_model_is_required_before_provisioning(stage):
    stage.foundation.write_text(stage.foundation.read_text().replace('crew_model_id = "approved-model"\n', ''))
    result = stage.run()
    assert result.returncode == 2 and 'requires an approved crew_model_id' in result.stderr
    assert not any(call[0] in ('terraform', 'crew-release') for call in stage.calls)


def test_omitted_model_retains_persisted_pin(stage):
    stage.foundation.write_text(stage.foundation.read_text().replace('crew_model_id = "approved-model"\n', ''))
    stage.published()
    values = json.loads(stage.state.read_text())
    values[PREFIX+'crew-model-id'] = 'retained-model'
    stage.state.write_text(json.dumps(values))
    result = stage.run()
    assert result.returncode == 73, result.stderr + result.stdout
    pipeline, = [call for call in stage.calls if call[0] == 'crew-release']
    assert pipeline[pipeline.index('--crew-model-id')+1] == 'retained-model'


def test_skip_image_cannot_accept_base_only_profile(stage):
    stage.published(profile='')
    result = stage.run('--skip-image')
    assert result.returncode == 2 and 'requires a published Crew AMI' in result.stderr
    assert not any(call[0] == 'crew-release' for call in stage.calls)


def test_user_data_keeps_existing_base_image_and_pinned_bundle(stage):
    stage.published(profile='')
    result = stage.run('--crew-bootstrap', 'user-data', '--crew-bundle-sha', 'b'*64, '--profile-revision', 'bundle-r1')
    assert result.returncode == 73, result.stderr + result.stdout
    assert not any(call[0] == 'crew-release' for call in stage.calls)
    assert 'Crew bootstrap: user-data' in result.stdout
