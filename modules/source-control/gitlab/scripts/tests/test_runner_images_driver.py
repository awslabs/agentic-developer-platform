"""Release artifact orchestration must retain source, identity and actual image proof."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

spec = importlib.util.spec_from_file_location('runner_images_driver', Path(__file__).resolve().parents[1] / 'build-runner-images.py')
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)


@pytest.fixture
def config():
    return {'account_id': '123456789012', 'region': 'us-east-1', 'source_revision': 'a' * 40}


def runtime_receipt(config):
    inputs = ['bootstrap/Dockerfile', 'bootstrap/requirements.lock', 'bootstrap/load_credentials.py',
              'bootstrap/job.Dockerfile', 'bootstrap/nonroot-helper.Dockerfile', 'ci/main.go', 'ci/main_test.go', 'ci/go.mod', 'ci/build.py']
    images = {name: f"123456789012.dkr.ecr.us-east-1.amazonaws.com/{repo}:{config['source_revision']}@sha256:" + 'b' * 64
              for name, repo in driver.build_runtime_images.REPOSITORIES.items()}
    return {**config, 'status': 'images_published', 'local_only': False, 'ami_produced': False, 'live_qualified': False,
            'builder_sha256': driver.digest(driver.RUNNERS / 'scripts/build_runtime_images.py'),
            'inputs': {name: driver.digest(driver.RUNNERS / name) for name in inputs},
            'runtime_checks': {'actual_helper_cache_init': 'pass', 'job_volume_writes': 'pass', 'static_ci_helper': 'pass',
                               'bootstrap_both_uids_and_connector': 'pass', 'uid': 10001, 'capabilities': 'none',
                               'no_new_privileges': True, 'network': 'none', 'live_gitlab_transfers_verified': False},
            'images': images, 'probe_image': images['job']}


def ecr_sdk(image_digest='sha256:' + 'b' * 64):
    return SimpleNamespace(client=lambda service: SimpleNamespace(describe_images=lambda **kwargs: {'imageDetails': [{'imageDigest': image_digest}]}))


def test_exact_published_images_require_actual_registry_readback(config):
    receipt = runtime_receipt(config)
    driver.verify_images(receipt, config, ecr_sdk())
    with pytest.raises(ValueError):
        driver.verify_images(receipt, config, ecr_sdk('sha256:' + 'c' * 64))


@pytest.mark.parametrize('field,value', [('status', 'failed'), ('local_only', True), ('account_id', '000000000000'),
                                      ('source_revision', 'c' * 40), ('builder_sha256', '0' * 64), ('live_qualified', True)])
def test_receipts_cannot_relabel_local_partial_foreign_or_different_source_work(config, field, value):
    receipt = runtime_receipt(config)
    receipt[field] = value
    with pytest.raises(ValueError):
        driver.verify_images(receipt, config, ecr_sdk())


@pytest.mark.parametrize('field,value', [('uid', 0), ('static_ci_helper', 'missing'), ('network', 'host'),
                                      ('live_gitlab_transfers_verified', True), ('actual_helper_cache_init', 'mock')])
def test_missing_actual_runtime_checks_cannot_be_reused(config, field, value):
    receipt = runtime_receipt(config)
    receipt['runtime_checks'][field] = value
    with pytest.raises(ValueError):
        driver.verify_images(receipt, config, ecr_sdk())


def test_changed_recipe_or_image_inventory_cannot_be_reused(config):
    receipt = runtime_receipt(config)
    receipt['inputs']['ci/main.go'] = '0' * 64
    with pytest.raises(ValueError):
        driver.verify_images(receipt, config, ecr_sdk())
    receipt = runtime_receipt(config)
    del receipt['images']['helper']
    with pytest.raises(ValueError):
        driver.verify_images(receipt, config, ecr_sdk())


def project(config):
    return {'arn': f"arn:aws:codebuild:us-east-1:{config['account_id']}:project/{driver.PROJECT}",
            'serviceRole': f"arn:aws:iam::{config['account_id']}:role/adp-dev-codebuild-gitlab-runner-bootstrap",
            'source': {'type': 'S3', 'location': f"adp-terraform-state-{config['account_id']}/codebuild/src/{driver.PROJECT}/explicit-source-required.zip",
                       'buildspec': 'codebuild/bs-gitlab-runner-bootstrap.yml'},
            'environment': {'type': 'LINUX_CONTAINER', 'privilegedMode': True, 'image': 'aws/codebuild/amazonlinux2-x86_64-standard:5.0'},
            'timeoutInMinutes': 60}


def test_target_uses_real_codebuild_timeout_field_and_exact_builder(config):
    current = project(config)
    repos = [{'repositoryName': name, 'registryId': config['account_id'], 'imageTagMutability': 'IMMUTABLE'}
             for name in driver.build_runtime_images.REPOSITORIES.values()]
    sdk = SimpleNamespace(client=lambda service: SimpleNamespace(batch_get_projects=lambda **kwargs: {'projects': [current]},
        describe_repositories=lambda **kwargs: {'repositories': repos}))
    assert driver.target(config, sdk) == 'adp-terraform-state-123456789012'
    current['serviceRole'] = 'arn:aws:iam::123456789012:role/admin'
    with pytest.raises(ValueError):
        driver.target(config, sdk)


def test_running_build_is_bound_to_immutable_archive_and_environment(config):
    build = project(config)
    key = 'codebuild/src/' + driver.PROJECT + '/reviewed.zip'
    build.update(projectName=driver.PROJECT)
    build['source']['location'] = 'adp-terraform-state-123456789012/' + key
    build['environment']['environmentVariables'] = [
        {'name': k, 'value': v} for k, v in {'ADP_SOURCE_SHA': config['source_revision'],
        'EXPECTED_ACCOUNT': config['account_id'], 'RUNNER_SOURCE_BUCKET': 'adp-terraform-state-123456789012'}.items()]
    driver.validate_build(build, config, key)
    build['source']['location'] += '-other'
    with pytest.raises(ValueError):
        driver.validate_build(build, config, key)


def test_access_denied_is_never_an_absent_build_object():
    class Denied(Exception):
        response = {'Error': {'Code': 'AccessDenied'}}
    sdk = SimpleNamespace(client=lambda service: SimpleNamespace(get_object=lambda **kwargs: (_ for _ in ()).throw(Denied())))
    with pytest.raises(Denied):
        driver.get_object(sdk, 'private', 'key', '123456789012')


def test_wrong_approved_archive_hash_cannot_upload_or_start(config, tmp_path):
    archive = tmp_path / 'source.zip'; archive.write_bytes(b'reviewed bytes')
    config_path = tmp_path / 'config'; config_path.write_text('{}')
    path = tmp_path / 'image-build.json'
    path.write_text(json.dumps({'config_sha256': driver.digest(config_path), 'driver_sha256': driver.digest(driver.__file__),
        'status': 'image_build_prepared', 'bucket': 'private', 'source_archive_sha256': driver.digest(archive), 'execution_sources': {}}))
    with patch.object(driver, 'config_file', return_value=config), patch.object(driver, 'source_check', return_value={}), \
         patch.object(driver.foundation, 'session'), patch.object(driver, 'target', return_value='private'), \
         patch.object(driver, 'get_object') as get_object, pytest.raises(ValueError):
        driver.run(config_path, path, '0' * 64)
    get_object.assert_not_called()
