#!/usr/bin/env python3
"""Retain installed Task/probe settings during partial infrastructure CI.

This does not select or activate a service. Full startup remains owned by the
canonical installer; partial plans must not erase its applied runtime inputs.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('task_input_upgrade_state', Path(__file__).with_name('upgrade-state.py'))
state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(state)


def from_show(document):
    if not isinstance(document, dict) or document.get('format_version') != '1.0':
        raise ValueError('Invalid original Terraform owner state')
    if 'values' not in document:
        if set(document) != {'format_version'}:
            raise ValueError('Invalid empty Terraform owner state')
        return {}
    values = document['values']
    rows = []
    for resource in values.get('root_module', {}).get('resources', []):
        if resource.get('mode') == 'managed':
            rows.append({'mode': 'managed', 'type': resource['type'], 'name': resource['name'],
                         'instances': [{'attributes': resource['values']}]})
    return {'outputs': values.get('outputs', {}), 'resources': rows}


def retained(original, module):
    saved = state.output(original, 'release_configuration', {})
    if not isinstance(saved, dict):
        raise ValueError('Invalid retained Task configuration')
    contract = json.loads((ROOT / 'config/release-defaults/preserved-inputs.json').read_text())[module]
    prefixes = ('task_api_', 'model_probe_', 'persona_model_probe_', 'internal_human_tasks_', 'internal_task_artifact_')
    result = {key: value for key, value in saved.items() if key in contract and key.startswith(prefixes)}
    if module == 'webhook-ingress':
        result.update(state.probe_scheduler_settings(original, saved))
    for resource, attrs in state.resources(original):
        if module == 'gateway' and resource['type'] == 'aws_iam_policy' and resource['name'] == 'gateway_task_api':
            if saved.get('task_api_prerequisites_enabled') is not True:
                raise ValueError('Installed Task policy has no matching retained selection; reconcile its owner')
        if resource['type'] == 'kubernetes_config_map' and resource['name'] == 'worker_gateway':
            if attrs.get('data', {}).get('ADP_TASK_API_ADMISSION_ENABLED') == 'true' and not any(
                    saved.get(key) is True for key in ('internal_human_tasks_admission_ready', 'task_api_admission_enabled')):
                raise ValueError('Live Task admission has no matching retained selection; reconcile its owner')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module', required=True, choices=('gateway', 'webhook-ingress'))
    args = parser.parse_args()
    try:
        print(json.dumps(retained(from_show(json.load(sys.stdin)), args.module)))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        parser.exit(1, 'Cannot preserve installed Task/probe inputs; review their original Terraform configuration.\n')
