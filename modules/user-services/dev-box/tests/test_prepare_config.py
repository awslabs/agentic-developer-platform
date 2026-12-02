"""Customer release configuration is complete, target-bound and portable."""
import copy
import importlib.util
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location('dev_box_config', ROOT / 'modules/user-services/dev-box/scripts/prepare-config.py')
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)


def inputs():
    return {
        'account_id': '111122223333', 'environment': 'staging', 'region': 'eu-west-1',
        'foundation': {
            'deployment_id': 'customer-staging-box', 'policy_org_id': 'customer-org',
            'vpc_id': 'vpc-0123456789abcdef0', 'private_subnet_id': 'subnet-0123456789abcdef0',
            'gateway_security_group_id': 'sg-0123456789abcdef0',
            'gateway_execute_arn': 'arn:aws:execute-api:eu-west-1:111122223333:abc123/staging',
            'run_table_arn': 'arn:aws:dynamodb:eu-west-1:111122223333:table/customer-registry',
            'crew_model_id': 'customer-approved-model:1', 'instance_size': 'm6i.xlarge',
            'template_revision': 'r1', 'workspace_disk_gb': 50, 'max_disk_gb': 50,
            'max_live_boxes': 1, 'max_running_boxes': 1, 'max_storage_gb': 150,
            'max_running_hours': 3, 'max_lease_minutes': 60, 'idle_stop_minutes': 15,
            'budget_usd': '10', 'instance_hour_rate_usd': '0.2',
            'disk_gb_hour_rate_usd': '0.0001', 'snapshot_gb_hour_rate_usd': '0.0001',
            'snapshot_retention_count': 2, 'snapshot_max_gb_per_owner': 100,
        },
        'platform': {
            'vpc_id': 'vpc-0123456789abcdef0', 'vpc_cidr_block': '10.23.0.0/16',
            'endpoint_subnet_ids': ['subnet-0123456789abcdef0'],
            'build_subnet_id': 'subnet-0123456789abcdef0', 'create_ssm_endpoints': True,
        },
    }


def render(root, data):
    CONFIG.prepare(root, data, '111122223333', 'staging', 'eu-west-1')


def test_rendered_modules_preserve_explicit_limits_and_existing_parser(tmp_path):
    render(tmp_path, inputs())
    modules = tmp_path / 'environments/staging/modules'
    foundation = modules / 'dev-box.tfvars'
    content = foundation.read_text()
    assert 'budget_usd = "10"' in content and 'stage_enabled = true' in content
    assert 'crew_bootstrap' not in content and '879318057152' not in content
    assert foundation.stat().st_mode & 0o777 == 0o600
    assert 'image_builder_enabled = true' in (modules / 'dev-box-platform.tfvars').read_text()
    # Terraform parses actual output and confirms JSON map/list values form HCL.
    result = subprocess.run(['terraform', 'fmt', '-check', '-no-color', str(foundation)], capture_output=True, text=True)
    assert result.returncode in (0, 3), result.stderr
    render(tmp_path, inputs())
    assert foundation.read_text() == content
    assert not list(modules.glob('*backend*'))


@pytest.mark.parametrize('running_limit', [1, 100])
def test_omitted_live_capacity_defaults_to_100_without_changing_other_inputs(tmp_path, running_limit):
    data = inputs()
    del data['foundation']['max_live_boxes']
    data['foundation']['max_running_boxes'] = running_limit
    before = copy.deepcopy(data)
    rendered = CONFIG.validate(data, '111122223333', 'staging', 'eu-west-1')['dev-box']
    assert rendered['max_live_boxes'] == 100
    for key, value in before['foundation'].items():
        assert rendered[key] == value, key
    render(tmp_path, data)
    assert 'max_live_boxes = 100\n' in (tmp_path / 'environments/staging/modules/dev-box.tfvars').read_text()
    assert data == before


@pytest.mark.parametrize('limit', [0, 1, 3, 250])
def test_explicit_live_capacity_is_preserved(tmp_path, limit):
    data = inputs()
    data['foundation'].update(max_live_boxes=limit, max_running_boxes=min(limit, 1))
    render(tmp_path, data)
    content = (tmp_path / 'environments/staging/modules/dev-box.tfvars').read_text()
    assert f'max_live_boxes = {limit}\n' in content


def test_omitted_live_capacity_still_bounds_explicit_concurrency_before_writes(tmp_path):
    data = inputs()
    del data['foundation']['max_live_boxes']
    data['foundation']['max_running_boxes'] = 101
    with pytest.raises(ValueError, match='limits are inconsistent'):
        render(tmp_path, data)
    assert not (tmp_path / 'environments').exists()


@pytest.mark.parametrize('group,key,value', [
    (None, 'account_id', '999988887777'), (None, 'environment', 'dev'), (None, 'region', 'us-east-1'),
    ('foundation', 'run_table_arn', 'arn:aws:dynamodb:eu-west-1:999988887777:table/foreign'),
    ('foundation', 'gateway_execute_arn', 'arn:aws:execute-api:us-east-1:111122223333:abc123/staging'),
    ('foundation', 'budget_usd', 250), ('foundation', 'max_live_boxes', True),
    ('foundation', 'max_live_boxes', None), ('foundation', 'max_live_boxes', '100'),
    ('foundation', 'max_live_boxes', -1), ('foundation', 'max_live_boxes', 1.5),
    ('foundation', 'max_running_hours', -1), ('foundation', 'crew_model_id', ''),
    ('foundation', 'policy_org_id', '${file("/private/token")}'),
    ('foundation', 'controller_principal_arn', 'arn:aws:iam::111122223333:role/operator'),
    ('platform', 'vpc_id', 'vpc-11111111111111111'),
    ('platform', 'create_ssm_endpoints', False), ('platform', 'vpc_cidr_block', 'invalid'),
    ('platform', 'build_subnet_id', 'subnet-11111111111111111'),
    ('foundation', 'allowed_sizes', ['m6i.xlarge', 'm6a.xlarge']),
    ('foundation', 'max_disk_gb', 1), ('foundation', 'max_running_boxes', 2),
])
def test_invalid_inputs_never_replace_either_module(tmp_path, group, key, value):
    render(tmp_path, inputs())
    before = {p: p.read_bytes() for p in tmp_path.rglob('*.tfvars')}
    data = inputs()
    (data[group] if group else data)[key] = value
    with pytest.raises(ValueError):
        render(tmp_path, data)
    assert before == {p: p.read_bytes() for p in before}


def test_every_required_input_is_explicit(tmp_path):
    for group, required in [('foundation', CONFIG.FOUNDATION), ('platform', CONFIG.PLATFORM)]:
        for key in required:
            data = inputs()
            del data[group][key]
            with pytest.raises(ValueError):
                render(tmp_path, data)
    assert not (tmp_path / 'environments').exists()


def test_existing_endpoints_and_explicit_fallback_rates(tmp_path):
    data = inputs()
    data['platform'].update(create_ssm_endpoints=False, existing_ssm_endpoint_security_group_id='sg-11111111111111111')
    data['foundation'].update(allowed_sizes=['m6i.xlarge', 'm6a.xlarge'], fallback_sizes=['m6a.xlarge'],
                              instance_hour_rates_usd={'m6a.xlarge': '0.19'})
    render(tmp_path, data)
    assert '"m6a.xlarge": "0.19"' in (tmp_path / 'environments/staging/modules/dev-box.tfvars').read_text()


def test_json_overlay_refuses_before_writes(tmp_path):
    modules = tmp_path / 'environments/staging/modules'
    modules.mkdir(parents=True)
    overlay = modules / 'dev-box-platform.tfvars.json'
    overlay.write_text('{}')
    with pytest.raises(ValueError, match='Ambiguous'):
        render(tmp_path, inputs())
    assert list(modules.iterdir()) == [overlay]
