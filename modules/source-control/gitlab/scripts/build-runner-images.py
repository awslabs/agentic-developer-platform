#!/usr/bin/env python3
"""Build the selected runner source with the isolated, reviewed CodeBuild project."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[4]
RUNNERS = ROOT / 'modules/source-control/gitlab/runners'
PROJECT = 'adp-dev-gitlab-runner-bootstrap'
spec = importlib.util.spec_from_file_location('runner_foundation', Path(__file__).with_name('prepare-runner-foundation.py'))
foundation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(foundation)
sys.path.insert(0, str(RUNNERS / 'scripts'))
import build_artifacts
import build_runtime_images

require, digest, save = foundation.require, foundation.digest, foundation.private_json


def config_file(path):
    require(path.stat().st_uid == os.getuid() and stat.S_IMODE(path.stat().st_mode) == 0o600,
            'Use a private mode-0600 configuration owned by this user')
    value = json.loads(path.read_text())
    require(set(value) == foundation.BASE_KEYS | {'operation_id', 'foundation_receipt'}, 'Unexpected image-build configuration')
    foundation.validate({k: value[k] for k in foundation.BASE_KEYS}, 'builder')
    require(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value['operation_id']), 'Use a fixed build operation UUID')
    pin = value['foundation_receipt']
    require(set(pin) == {'path', 'sha256'} and digest(pin['path']) == pin['sha256'], 'Builder foundation receipt differs')
    receipt = json.loads(Path(pin['path']).read_text())
    require(receipt['status'] == 'foundation_verified' and receipt['stage'] == 'builder'
            and receipt['account_id'] == value['account_id'] and receipt['zero_managed_changes'] is True
            and receipt['backend']['key'] == 'dev/modules/gitlab-runner-build/terraform.tfstate', 'Builder foundation is not verified')
    return value


def target(config, sdk):
    account, region = config['account_id'], config['region']
    bucket = 'adp-terraform-state-' + account
    projects = sdk.client('codebuild').batch_get_projects(names=[PROJECT])['projects']
    require(len(projects) == 1, 'Isolated runner builder is missing')
    project = projects[0]
    require(project['arn'] == f'arn:aws:codebuild:{region}:{account}:project/{PROJECT}'
            and project['serviceRole'] == f'arn:aws:iam::{account}:role/adp-dev-codebuild-gitlab-runner-bootstrap'
            and project['source']['type'] == 'S3'
            and project['source']['location'] == f'{bucket}/codebuild/src/{PROJECT}/explicit-source-required.zip'
            and project['source']['buildspec'] == 'codebuild/bs-gitlab-runner-bootstrap.yml'
            and project['environment']['privilegedMode'] is True
            and project['environment']['type'] == 'LINUX_CONTAINER'
            and project['environment']['image'] == 'aws/codebuild/amazonlinux2-x86_64-standard:5.0'
            and project['timeoutInMinutes'] <= 60, 'Builder project differs from the reviewed recipe or identity')
    repos = sdk.client('ecr').describe_repositories(repositoryNames=list(build_runtime_images.REPOSITORIES.values()))['repositories']
    require({r['repositoryName'] for r in repos} == set(build_runtime_images.REPOSITORIES.values())
            and all(r['registryId'] == account and r['imageTagMutability'] == 'IMMUTABLE' for r in repos),
            'Exact immutable runner repositories are required')
    return bucket


def get_object(sdk, bucket, key, account):
    try:
        obj = sdk.client('s3').get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)
    except Exception as error:
        if getattr(error, 'response', {}).get('Error', {}).get('Code') == 'NoSuchKey':
            return None
        raise
    try:
        raw = obj['Body'].read()
    finally:
        obj['Body'].close()
    require(obj.get('ServerSideEncryption') in ('AES256', 'aws:kms'), 'Private build object is not encrypted')
    return raw


def verify_images(receipt, config, sdk):
    require(receipt['status'] == 'images_published' and receipt['local_only'] is False
            and receipt['source_revision'] == config['source_revision'] and receipt['account_id'] == config['account_id']
            and receipt['region'] == config['region'] and receipt['ami_produced'] is False and receipt['live_qualified'] is False,
            'Published image receipt has a different source, target or stage')
    require(receipt['builder_sha256'] == digest(RUNNERS / 'scripts/build_runtime_images.py'), 'Image builder source differs')
    required_inputs = {'bootstrap/Dockerfile', 'bootstrap/requirements.lock', 'bootstrap/load_credentials.py',
                       'bootstrap/job.Dockerfile', 'bootstrap/nonroot-helper.Dockerfile',
                       'ci/main.go', 'ci/main_test.go', 'ci/go.mod', 'ci/build.py'}
    require(set(receipt['inputs']) == required_inputs
            and all(digest(RUNNERS / name) == expected for name, expected in receipt['inputs'].items()), 'Image recipe inputs differ')
    checks = receipt['runtime_checks']
    require(all(checks.get(name) == 'pass' for name in ('actual_helper_cache_init', 'job_volume_writes',
                'static_ci_helper', 'bootstrap_both_uids_and_connector'))
            and checks.get('uid') == 10001 and checks.get('capabilities') == 'none'
            and checks.get('no_new_privileges') is True and checks.get('network') == 'none'
            and checks.get('live_gitlab_transfers_verified') is False, 'Actual image runtime checks are incomplete')
    require(set(receipt['images']) == set(build_runtime_images.REPOSITORIES), 'Image inventory differs')
    for name, repository in build_runtime_images.REPOSITORIES.items():
        details = sdk.client('ecr').describe_images(repositoryName=repository,
            imageIds=[{'imageTag': config['source_revision']}])['imageDetails']
        require(len(details) == 1 and re.fullmatch(r'sha256:[0-9a-f]{64}', details[0]['imageDigest']), 'Published ECR digest is unavailable')
        expected = f"{config['account_id']}.dkr.ecr.{config['region']}.amazonaws.com/{repository}:{config['source_revision']}@{details[0]['imageDigest']}"
        require(receipt['images'][name] == expected, 'Published digest differs from the retained image receipt')
    require(receipt['probe_image'] == receipt['images']['job'], 'Probe must use the qualified job image')


def validate_build(build, config, source_key):
    require(build['projectName'] == PROJECT and build['serviceRole'] == f"arn:aws:iam::{config['account_id']}:role/adp-dev-codebuild-gitlab-runner-bootstrap"
            and build['source']['type'] == 'S3'
            and build['source']['location'] == f"adp-terraform-state-{config['account_id']}/{source_key}"
            and build['source']['buildspec'] == 'codebuild/bs-gitlab-runner-bootstrap.yml', 'Started build source or execution identity differs')
    expected = {'ADP_SOURCE_SHA': config['source_revision'], 'EXPECTED_ACCOUNT': config['account_id'],
                'RUNNER_SOURCE_BUCKET': 'adp-terraform-state-' + config['account_id']}
    actual = {v['name']: v['value'] for v in build['environment']['environmentVariables']}
    require(all(actual.get(k) == v for k, v in expected.items()), 'Started build source bindings differ')


def source_check(config, directory):
    env = foundation.environment(config, directory)
    sha = foundation.execute(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], env, directory / 'source.private.log').stdout.decode().strip()
    require(sha == config['source_revision'], 'Checked-out source differs from the reviewed release')
    foundation.execute(['git', '-C', str(ROOT), 'diff', '--exit-code', 'HEAD', '--', str(RUNNERS),
                        str(ROOT / 'codebuild/bs-gitlab-runner-bootstrap.yml')], env, directory / 'source-clean.private.log')
    return foundation.execution_sources(sha, [RUNNERS, ROOT / 'modules/source-control/gitlab/scripts',
                                              ROOT / 'codebuild/bs-gitlab-runner-bootstrap.yml'])


def prepare(config_path, directory):
    config = config_file(config_path)
    require(not directory.exists() and not directory.resolve().is_relative_to(ROOT), 'Use a new private work directory outside source')
    directory.mkdir(parents=True, mode=0o700)
    executable = source_check(config, directory)
    sdk = foundation.session(config)
    bucket = target(config, sdk)
    lock = json.loads((RUNNERS / 'versions.lock.json').read_text())
    build_runtime_images.inputs(lock, RUNNERS)  # Image construction does not require a produced AMI.
    result = {'schema_version': 1, 'status': 'image_build_prepared', 'config_sha256': digest(config_path),
        'driver_sha256': digest(__file__), 'account_id': config['account_id'], 'source_revision': config['source_revision'],
        'region': config['region'], 'environment': config['environment'], 'profile': config['aws_profile'],
        'operator_role_arn': config['operator_role_arn'], 'foundation_receipt': config['foundation_receipt'],
        'operation_id': config['operation_id'], 'bucket': bucket, 'ami_produced': False, 'live_qualified': False,
        'execution_sources': executable,
        'runtime_receipt_key': f"gitlab-runners/artifacts/{config['source_revision']}/{config['region']}/runtime-images.json"}
    published = get_object(sdk, bucket, result['runtime_receipt_key'], config['account_id'])
    if published is not None:
        verify_images(json.loads(published), config, sdk)
        (directory / 'runtime-images.private.json').write_bytes(published)
        (directory / 'runtime-images.private.json').chmod(0o600)
        result.update(status='existing_images_verified', runtime_receipt_sha256=digest(directory / 'runtime-images.private.json'))
        save(directory / 'image-build.json', result)
        return directory / 'image-build.json'
    for repository in build_runtime_images.REPOSITORIES.values():
        foundation.resource_absent(lambda: sdk.client('ecr').describe_images(repositoryName=repository,
                                   imageIds=[{'imageTag': config['source_revision']}]), 'ImageNotFoundException')
    result['source_key'] = f"codebuild/src/{PROJECT}/{config['source_revision']}-{config['operation_id']}.zip"
    require(get_object(sdk, bucket, result['source_key'], config['account_id']) is None,
            'Operation source already exists; resume or reconcile its original build receipt')
    plugin = lock['fleeting_plugin']
    raw = get_object(sdk, bucket, plugin['s3_key'], config['account_id'])
    result['upstream_upload_required'] = raw is None
    if raw is None:
        require(plugin['upstream_source'] == 'https://gitlab.com/api/v4/projects/39457165/packages/generic/releases/v1.3.1/fleeting-plugin-aws-linux-amd64',
                'Unexpected connector upstream')
        with urllib.request.urlopen(plugin['upstream_source'], timeout=60) as response:
            raw = response.read(128 * 1024 * 1024 + 1)
        require(len(raw) <= 128 * 1024 * 1024, 'Connector download exceeds bound')
    build_artifacts.stage_plugin(raw, plugin['sha256'], directory / 'fleeting-plugin-aws')
    result.update(upstream_key=plugin['s3_key'], upstream_sha256=plugin['sha256'])
    archive = directory / 'source.zip'
    foundation.execute(['git', '-C', str(ROOT), 'archive', '--format=zip', '--output=' + str(archive),
                        config['source_revision'], 'modules/source-control/gitlab/runners', 'codebuild/bs-gitlab-runner-bootstrap.yml'],
                       foundation.environment(config, directory), directory / 'archive.private.log')
    archive.chmod(0o600)
    result.update(source_archive_sha256=digest(archive), source_archive_bytes=archive.stat().st_size)
    save(directory / 'image-build.json', result)
    return directory / 'image-build.json'


def run(config_path, receipt_path, approved_hash=None, resume=False):
    config = config_file(config_path)
    directory = receipt_path.parent
    result = json.loads(receipt_path.read_text())
    require(result['config_sha256'] == digest(config_path) and result['driver_sha256'] == digest(__file__), 'Build configuration or driver changed')
    require(source_check(config, directory) == result['execution_sources'], 'Executable source inventory changed')
    sdk = foundation.session(config)
    bucket = target(config, sdk)
    require(result['bucket'] == bucket, 'Build bucket differs')
    if result['status'] == 'existing_images_verified':
        verify_images(json.loads((directory / 'runtime-images.private.json').read_text()), config, sdk)
        return receipt_path
    require(digest(directory / 'source.zip') == result['source_archive_sha256'], 'Prepared source archive changed')
    if not resume:
        require(result['status'] == 'image_build_prepared' and approved_hash == result['source_archive_sha256'],
                'Execution requires the reviewed source archive hash')
        # Fresh checks before publication: no success receipt, tags or prior source operation.
        require(get_object(sdk, bucket, result['runtime_receipt_key'], config['account_id']) is None
                and get_object(sdk, bucket, result['source_key'], config['account_id']) is None, 'Build inputs changed; reconcile before retry')
        for repository in build_runtime_images.REPOSITORIES.values():
            foundation.resource_absent(lambda: sdk.client('ecr').describe_images(repositoryName=repository,
                                       imageIds=[{'imageTag': config['source_revision']}]), 'ImageNotFoundException')
        plugin = directory / 'fleeting-plugin-aws'
        require(digest(plugin) == result['upstream_sha256'], 'Prepared connector changed')
        existing = get_object(sdk, bucket, result['upstream_key'], config['account_id'])
        if existing is None:
            sdk.client('s3').put_object(Bucket=bucket, Key=result['upstream_key'], Body=plugin.read_bytes(),
                ServerSideEncryption='AES256', IfNoneMatch='*', ExpectedBucketOwner=config['account_id'])
            existing = get_object(sdk, bucket, result['upstream_key'], config['account_id'])
        require(hashlib.sha256(existing).hexdigest() == result['upstream_sha256'], 'Published connector differs')
        result.update(status='source_upload_pending', started_at=datetime.now(timezone.utc).isoformat())
        save(receipt_path, result)
        with (directory / 'source.zip').open('rb') as source:
            sdk.client('s3').put_object(Bucket=bucket, Key=result['source_key'], Body=source, ServerSideEncryption='AES256',
                IfNoneMatch='*', ExpectedBucketOwner=config['account_id'],
                Metadata={'source-revision': config['source_revision'], 'sha256': result['source_archive_sha256']})
        source = get_object(sdk, bucket, result['source_key'], config['account_id'])
        require(hashlib.sha256(source).hexdigest() == result['source_archive_sha256'], 'Published source readback differs')
        result['status'] = 'start_pending'
        save(receipt_path, result)
        build = sdk.client('codebuild').start_build(projectName=PROJECT, sourceLocationOverride=bucket + '/' + result['source_key'],
            idempotencyToken=config['operation_id'], environmentVariablesOverride=[
                {'name': name, 'value': value, 'type': 'PLAINTEXT'} for name, value in
                {'ADP_SOURCE_SHA': config['source_revision'], 'EXPECTED_ACCOUNT': config['account_id'], 'RUNNER_SOURCE_BUCKET': bucket}.items()])['build']
        result.update(build_id=build['id'], status='in_progress')
        save(receipt_path, result)
        try:
            validate_build(build, config, result['source_key'])
        except Exception:
            result['status'] = 'unexpected_started_build_requires_reconciliation'
            save(receipt_path, result)
            sdk.client('codebuild').stop_build(id=build['id'])
            raise
    else:
        require(result['status'] == 'in_progress' and result.get('build_id'), 'Only a recorded running build can resume; reconcile ambiguous starts')
    deadline = time.monotonic() + 3900
    while time.monotonic() < deadline:
        builds = sdk.client('codebuild').batch_get_builds(ids=[result['build_id']])['builds']
        require(len(builds) == 1, 'Recorded build is unavailable')
        build = builds[0]
        validate_build(build, config, result['source_key'])
        result['codebuild_status'] = build['buildStatus']
        save(receipt_path, result)
        if build['buildStatus'] != 'IN_PROGRESS':
            break
        print('Runner image build is in progress.', flush=True)
        time.sleep(15)
    if result.get('codebuild_status') != 'SUCCEEDED':
        if result.get('codebuild_status') != 'IN_PROGRESS':
            result['status'] = 'failed_reconcile_before_retry'
        save(receipt_path, result)
        raise ValueError('Build did not succeed; retain partial image evidence and reconcile before retry')
    published = get_object(sdk, bucket, result['runtime_receipt_key'], config['account_id'])
    require(published is not None, 'Successful build has no published runtime receipt')
    verify_images(json.loads(published), config, sdk)
    (directory / 'runtime-images.private.json').write_bytes(published)
    (directory / 'runtime-images.private.json').chmod(0o600)
    result.update(status='images_verified', runtime_receipt_sha256=digest(directory / 'runtime-images.private.json'),
                  finished_at=datetime.now(timezone.utc).isoformat())
    save(receipt_path, result)
    return receipt_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--approved-source-sha256')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--execute', action='store_true')
    modes.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    try:
        if args.execute or args.resume:
            require(args.receipt is not None and args.work_dir is None, 'Use the retained build receipt')
            receipt = run(args.config, args.receipt, args.approved_source_sha256, args.resume)
        else:
            require(args.work_dir is not None and args.receipt is None and args.approved_source_sha256 is None, 'Preparation requires a fresh work directory')
            receipt = prepare(args.config, args.work_dir)
        print(f'Runner image stage recorded: {receipt}; AMI and live qualification remain separate.')
    except Exception as error:
        code = getattr(error, 'response', {}).get('Error', {}).get('Code', type(error).__name__)
        parser.exit(1, f'Runner image stage stopped ({code}); retain its private receipt and reconcile before retry.\n')


if __name__ == '__main__':
    main()
