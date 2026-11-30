"""Partial CI must retain installed Task readiness and explicit probe holds."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'internal_task_inputs.py'
SPEC = importlib.util.spec_from_file_location('internal_task_inputs_test', SCRIPT)
inputs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inputs)


def show(saved, resources=None):
    return {'format_version': '1.0', 'values': {'outputs': {'release_configuration': {'value': saved}},
            'root_module': {'resources': resources or []}}}


@pytest.mark.parametrize('module,saved', [
    ('gateway', {'task_api_prerequisites_enabled': True, 'task_api_flags': {'admission': True, 'read': True, 'worker': True, 'recovery': True},
                 'task_api_artifact_bucket_name': 'owned', 'task_api_runtime_bindings': {'queue_url': 'original'},
                 'model_probe_enabled': False, 'model_probe_max_slots_per_cycle': 0, 'model_probe_budget_usd_per_cycle': '0',
                 'model_probe_max_budget_usd_per_attempt': '0', 'model_probe_evidence_ttl_hours': 48,
                 'model_probe_model_allowlist': ['selected'], 'persona_model_probe_destination_enabled': False}),
    ('webhook-ingress', {'internal_human_tasks_enabled': False, 'internal_human_tasks_admission_ready': False,
                         'internal_task_artifact_bucket_name': 'owned', 'task_api_worker_enabled': True,
                         'task_api_recovery_enabled': True, 'task_api_admission_enabled': False,
                         'persona_model_probe_enabled': False, 'persona_model_probe_schedule': '17 3 * * *',
                         'persona_model_probe_deadline_seconds': 60}),
])
def test_cli_preserves_applied_flags_and_zero_limits_without_emitting_other_state(module, saved):
    document = show(dict(saved, unrelated_secret='DO-NOT-PRINT', create_test_users=True))
    result = subprocess.run(['python3', str(SCRIPT), '--module', module], input=json.dumps(document),
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == saved
    assert 'DO-NOT-PRINT' not in result.stdout + result.stderr


def test_empty_state_cannot_select_new_runtime_or_budget():
    assert inputs.retained(inputs.from_show({'format_version': '1.0'}), 'gateway') == {}
    assert inputs.retained(inputs.from_show(show({})), 'webhook-ingress') == {}


@pytest.mark.parametrize('module,resource', [
    ('gateway', {'mode': 'managed', 'type': 'aws_iam_policy', 'name': 'gateway_task_api', 'values': {}}),
    ('webhook-ingress', {'mode': 'managed', 'type': 'kubernetes_config_map', 'name': 'worker_gateway',
                         'values': {'data': {'ADP_TASK_API_ADMISSION_ENABLED': 'true'}}}),
])
def test_missing_retained_runtime_refuses_instead_of_planning_destructive_defaults(module, resource):
    with pytest.raises(ValueError, match='retained selection'):
        inputs.retained(inputs.from_show(show({}, [resource])), module)


def test_old_scheduler_hold_is_recovered_without_enabling_daily_probes():
    resource = {'mode': 'managed', 'type': 'kubernetes_cron_job_v1', 'name': 'persona_model_probe',
                'values': {'spec': [{'suspend': True, 'schedule': '2 4 * * *',
                                   'job_template': [{'spec': [{'active_deadline_seconds': 300}]}]}]}}
    assert inputs.retained(inputs.from_show(show({}, [resource])), 'webhook-ingress') == {
        'persona_model_probe_enabled': False, 'persona_model_probe_schedule': '2 4 * * *',
        'persona_model_probe_deadline_seconds': 300}


@pytest.mark.parametrize('name,module', [('gateway-infra-plan.yml', 'gateway'), ('gateway-infra-apply.yml', 'gateway'),
                                        ('webhook-ingress-deploy.yml', 'webhook-ingress')])
def test_actual_partial_workflow_retains_inputs_without_calling_startup(name, module):
    import yaml
    source = SCRIPT.parents[2] / '.github/workflows' / name
    workflow = yaml.safe_load(source.read_text())
    blocks = [step.get('run', '') for job in workflow['jobs'].values() for step in job.get('steps', [])]
    retention = [block for block in blocks if 'internal_task_inputs.py' in block]
    assert len(retention) == 1 and '--module ' + module in retention[0]
    assert 'umask 077' in retention[0]
    plans = [block for block in blocks if 'terraform plan -var-file=' in block or 'terraform-webhook.sh apply' in block]
    assert plans and all('-var-file="$ADP_TASK_INPUTS"' in block for block in plans)
    assert not any('task_model_readiness.py' in block or 'internal_tasks.py' in block for block in blocks)
