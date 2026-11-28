"""Run the real stage with offline cloud/build boundaries; stop at foundation init."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from image_source_fixtures import SOURCE as IMAGE_SOURCE, git, source_repo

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
if name == 'git':
    if 'archive' in args:
        sys.stdout.buffer.write(Path(os.environ['FIXTURE_ARCHIVE']).read_bytes())
    else: print('a' * 40)
elif name == 'kubectl': print('arn:aws:iam::111122223333:role/gateway')
elif name == 'terraform':
    if '/infra/platform' not in args[0]:
        if not (os.environ.get('FIXTURE_FOUNDATION_PLAN') and 'init' in args): sys.exit(73)
    if 'show' in args: print('{"resource_changes": []}')
    if 'apply' in args:
        state.update({prefix+'kms-key-arn': 'arn:aws:kms:us-east-1:111122223333:key/'+'a'*36,
                      prefix+'ssm-endpoint-security-group-id': 'sg-0123456789abcdef0'})
elif args[:2] == ['sts', 'get-caller-identity']: print('111122223333')
elif args[:2] == ['ssm', 'get-parameter']:
    value = state.get(flag('--name'))
    if value is None: sys.exit(255)
    print(value)
elif args[0] == 'dynamodb': print('[]' if '--output' in args and flag('--output') == 'json' else 'None')
elif args[:2] == ['ec2', 'describe-images']:
    print(json.dumps({'Images': [{'ImageId': 'ami-0123456789abcdef0', 'OwnerId': '111122223333',
                                 'State': 'available', 'Public': False, 'Tags': state.get('image_tags', [])}]}))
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
    source = source_repo(tmp_path / 'guest-source')
    source_sha = git(source, 'rev-parse', 'HEAD')
    archive = tmp_path / 'guest-source.tar'
    git(source, 'archive', '--format=tar', f'--output={archive}', source_sha)
    digest = IMAGE_SOURCE.archived_fingerprint(source, source_sha)
    scripts = tmp_path / 'modules/user-services/dev-box/scripts'
    scripts.mkdir(parents=True)
    shutil.copy(MODULE / 'scripts/deploy-dev-box.sh', scripts)
    shutil.copy(MODULE / 'scripts/image_source.py', scripts)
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
    env = {key: value for key, value in os.environ.items() if not key.startswith('ADP_')}
    env.update(PATH=f'{binaries}:{os.environ["PATH"]}', FIXTURE_STATE=str(state), FIXTURE_LOG=str(log),
               FIXTURE_ARCHIVE=str(archive))

    class Stage:
        def run(self, *args):
            return subprocess.run(['bash', str(scripts / 'deploy-dev-box.sh'), '--env', 'dev', '--region', 'us-east-1', *args],
                                  env=env, capture_output=True, text=True)

        def run_from_full_update(self):
            launcher = (ROOT / 'platform/scripts/deploy-all.sh').read_text()
            block = 'if deploy_phase_begin dev-box; then' + launcher.split('if deploy_phase_begin dev-box; then', 1)[1]
            block = block.split('\nrefresh_credentials', 1)[0]
            setup = ('set -eu\ndeploy_phase_begin() { return 0; }; deploy_phase_complete() { :; }; '
                     'step() { :; }; refresh_credentials() { :; }; ok() { :; }; fail() { echo "$1"; exit 79; }\n')
            return subprocess.run(['bash', '-c', setup + block], capture_output=True, text=True,
                                  env={**env, 'DEV_BOX_MODE': 'on', 'UPDATE_MODE': 'true', 'CONFIRM_DESTRUCTIVE': 'false',
                                       'ROOT_DIR': str(tmp_path), 'ENVIRONMENT': 'dev', 'AWS_REGION': 'us-east-1'})

        def published(self, profile='r1'):
            values = {PREFIX+key: value for key, value in {
                'image-id': AMI, 'image-revision': 'base-crew-'+profile if profile else 'base-r1',
                'image-source-revision': SOURCE, 'profile-revision': profile}.items()}
            tags = {'adp:component': 'dev-box', 'adp:environment': 'dev', 'adp:image-builder': 'adp-dev-dev-box-image',
                    'adp:image-revision': values[PREFIX+'image-revision'], 'adp:source-revision': SOURCE,
                    IMAGE_SOURCE.TAG: digest}
            if profile:
                tags['adp:profile-revision'] = profile
            values['image_tags'] = [{'Key': key, 'Value': value} for key, value in tags.items()]
            state.write_text(json.dumps(values))

        def configure_through_launcher(self):
            # Exercise the real top-level --update --dev-box-only config route.
            # Halt at the subsequent Terraform helper boundary, then use the
            # same rendered files in the actual module stage below.
            for name in ('deploy-all.sh', 'deploy-prerequisites.sh', 'gateway-rollout.sh', 'load-deploy-config.sh',
                         'crew_dashboard_inputs.py'):
                shutil.copy(ROOT / 'platform/scripts' / name, platform / name)
            (platform / 'terraform-update.sh').write_text('exit 79\n')
            shutil.copy(MODULE / 'scripts/prepare-config.py', scripts)
            doc = (ROOT / 'docs/adp-platform-deployment/dev-box-setup.md').read_text()
            data = json.loads(doc.split('```json\n', 1)[1].split('\n```', 1)[0])
            data['foundation']['crew_model_id'] = 'approved-model'
            private_config = tmp_path / 'customer dev-box.json'
            private_config.write_text(json.dumps(data))
            result = subprocess.run(['bash', str(platform / 'deploy-all.sh'), '--update', '--dev-box-only',
                                     '--env', 'dev', '--region', 'us-east-1', '--dev-box-config', str(private_config)],
                                    env=env, text=True, capture_output=True)
            assert result.returncode == 79, result.stderr + result.stdout
            assert 'Prepared target-bound Dev Box inputs' in result.stdout
            assert 'crew_bootstrap' not in foundation.read_text()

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


@pytest.mark.parametrize('changed,skip', [(False, False), (True, False), (True, True)])
def test_normal_update_delivers_changed_guest_source_and_reuses_unchanged_ami(stage, changed, skip):
    stage.published()
    if changed:
        values = json.loads(stage.state.read_text())
        next(tag for tag in values['image_tags'] if tag['Key'] == IMAGE_SOURCE.TAG)['Value'] = 'd'*64
        stage.state.write_text(json.dumps(values))
    stage.configure_through_launcher()
    result = stage.run('--update', '--skip-image') if skip else stage.run_from_full_update()
    assert result.returncode == (73 if skip else 79), result.stderr + result.stdout
    pipeline, = [call for call in stage.calls if call[0] == 'crew-release']
    assert ('--pin' in pipeline) == (changed and not skip)
    assert ('--skip-image' in pipeline) == (not changed or skip)
    reads = [call for call in stage.calls if call[:3] == ['aws', 'ec2', 'describe-images']]
    assert bool(reads) is not skip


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


@pytest.mark.parametrize('mode', [None, 'image', 'user-data'])
def test_actual_config_route_retains_live_mode_and_defaults_only_new_install(stage, mode):
    if mode:
        stage.published(profile='r1' if mode == 'image' else '')
        values = json.loads(stage.state.read_text())
        values.update({PREFIX+'crew-bootstrap': mode, PREFIX+'crew-bundle-sha256': 'b'*64,
                       PREFIX+'crew-bundle-revision': 'bundle-r1'})
        stage.state.write_text(json.dumps(values))
    stage.configure_through_launcher()
    result = stage.run()
    assert result.returncode == 73, result.stderr + result.stdout
    pipelines = [call for call in stage.calls if call[0] == 'crew-release']
    if mode == 'user-data':
        assert not pipelines and 'Crew bootstrap: user-data' in result.stdout
    else:
        pipeline, = pipelines
        assert ('--pin' if mode is None else '--skip-image') in pipeline


def base_with_stale_profile(stage, extra_tags=None):
    stage.published()
    values = json.loads(stage.state.read_text())
    values[PREFIX+'image-revision'] = 'base-r1'
    tags = {'adp:component': 'dev-box', 'adp:environment': 'dev', 'adp:image-builder': 'adp-dev-dev-box-image',
            'adp:image-revision': 'base-r1', 'adp:source-revision': SOURCE}
    tags.update(extra_tags or {})
    values['image_tags'] = [{'Key': key, 'Value': value} for key, value in tags.items()]
    stage.state.write_text(json.dumps(values))


def test_verified_base_ami_with_stale_ssm_profile_is_rebuilt(stage):
    base_with_stale_profile(stage)
    result = stage.run()
    assert result.returncode == 73, result.stderr + result.stdout
    pipeline, = [call for call in stage.calls if call[0] == 'crew-release']
    assert '--pin' in pipeline and '--skip-image' not in pipeline
    tag_read = next(call for call in stage.calls if call[:3] == ['aws', 'ec2', 'describe-images'])
    assert tag_read[tag_read.index('--image-ids')+1] == AMI
    assert stage.calls.index(tag_read) < stage.calls.index(pipeline)


@pytest.mark.parametrize('tags', [
    {'adp:profile-revision': 'r1'}, {'adp:component': 'unrelated'},
    {'adp:image-revision': 'base-crew-r1'}, {'adp:source-revision': 'b'*40},
])
def test_inconsistent_base_tags_do_not_trigger_automatic_rebuild(stage, tags):
    base_with_stale_profile(stage, tags)
    result = stage.run()
    assert result.returncode == 2 and 'published AMI ownership or source check failed' in result.stderr
    assert not any(call[0] == 'crew-release' for call in stage.calls)
    assert not any(call[0] == 'terraform' and '/infra/platform' not in call[1] for call in stage.calls)


@pytest.mark.parametrize('skip,mode', [('false', 'false'), ('true', 'auto'), ('true', 'true')])
def test_owner_verification_opt_out_never_discovers_credentials(tmp_path, skip, mode):
    # Execute the original stage's verification boundary, with fake owner tools;
    # earlier infrastructure stages are independent of credential discovery.
    source = (MODULE / 'scripts/deploy-dev-box.sh').read_text()
    verification = source.split('step "[7/7] Live verification"', 1)[1].split('\necho ""', 1)[0]
    calls = tmp_path / 'owner-calls'
    adp = tmp_path / 'adp'
    adp.write_text('#!/bin/sh\necho token >> "$OWNER_CALLS"\nexit 0\n')
    adp.chmod(0o755)
    for name in ('verify-dev-box.py', 'verify-owner-paths.py'):
        (tmp_path / name).write_text('raise AssertionError("owner verifier must not run")\n')
    env = {key: value for key, value in os.environ.items() if not key.startswith('ADP_')}
    env.update(PATH=f'{tmp_path}:{os.environ["PATH"]}', HOME=str(tmp_path), OWNER_CALLS=str(calls),
               SKIP_VERIFY=skip, VERIFY_LIVE=mode, SCRIPT_DIR=str(tmp_path), ENVIRONMENT='dev', AWS_REGION='us-east-1')
    result = subprocess.run(['bash', '-c', 'set -eu\nwarn() { echo "$1"; }\n' + verification],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not calls.exists()
    assert 'No operator token available' not in result.stdout


@pytest.mark.parametrize("published,explicit,expected", [(None, None, "inactivity"), ("legacy", None, "fixed"),
    ("fixed", None, "fixed"), ("inactivity", None, "inactivity"), ("inactivity", "fixed", "fixed")])
def test_canonical_stage_preserves_legacy_leases_and_defaults_only_new_inactivity(stage, published, explicit, expected):
    stage.published()
    values = json.loads(stage.state.read_text())
    if published:
        values[PREFIX + "deployment-id"] = "customer-box"
        if published != "legacy":
            values[PREFIX + "lease-mode"] = published
    stage.state.write_text(json.dumps(values))
    if explicit:
        stage.foundation.write_text(stage.foundation.read_text() + f'lease_mode = "{explicit}"\nmax_lease_minutes = 17\nidle_stop_minutes = 7\n')
    values.update({PREFIX + "kms-key-arn": "arn:aws:kms:us-east-1:111122223333:key/" + "a" * 36,
                   PREFIX + "ssm-endpoint-security-group-id": "sg-0123456789abcdef0"})
    stage.state.write_text(json.dumps(values))
    stage.env["FIXTURE_FOUNDATION_PLAN"] = "1"
    result = stage.run("--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    plan, = [line for line in result.stdout.splitlines() if line.startswith("dry-run: terraform") and "/infra/platform" not in line]
    assert f"lease_mode={expected}" in plan
    assert ("max_lease_minutes=30" in plan) == (expected == "inactivity" and not explicit)
    assert ("idle_stop_minutes=4320" in plan) == (expected == "inactivity" and not explicit)
